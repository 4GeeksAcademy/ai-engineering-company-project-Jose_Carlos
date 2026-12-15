"""El asistente RAG de TrackFlow como grafo de LangGraph (hito 25).

    uv run python -m data.pipelines.agent --check                      # compila y dibuja el grafo
    uv run python -m data.pipelines.agent "¿Cuál es la ventana de devolución estándar?"
    uv run python -m data.pipelines.agent --trace <run_id>             # trace de una corrida guardada

No reescribe el RAG: orquesta las piezas que ya existían en data/pipelines/rag.py para que cada
etapa deje de ser una «caja negra» y quede registrada.

    START ─► receive_question ──valid──► retrieve ──retrieved──► generate_answer ─► END
                    │                        │
                    └──────failed──► END ◄───┘failed

* receive_question  valida y limpia la pregunta            (rag.validate_question)
* retrieve          busca en Qdrant los chunks relevantes  (rag.retrieve)
* generate_answer   redacta la respuesta con ese contexto  (rag.generate_answer)

Las tres reglas del tech lead, y dónde se cumplen:

1. Compilar antes de ejecutar: build_graph() devuelve el grafo YA compilado (compile() valida la
   estructura: nodos inexistentes, nodos sin salida, entradas sin camino...). La API lo compila al
   arrancar (lifespan de services/api/main.py) y `--check` lo compila sin ejecutar nada.
2. Estado mínimo y explícito: AgentState tiene 4 claves (question, context, answer, error).
   Ni historial de conversación ni mensajes: cada corrida es una pregunta independiente.
3. Cada corrida deja un trace consultable: un checkpointer guarda el estado tras CADA nodo
   (durability="sync"), y get_trace() reconstruye a partir de esos checkpoints qué nodos se
   ejecutaron, en qué orden, qué produjo cada uno y cuánto tardó.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sqlite3
import time
import uuid
from dataclasses import dataclass
from datetime import datetime
from functools import lru_cache, wraps
from pathlib import Path
from typing import Any, Callable, Literal, TypedDict

from langgraph.graph import END, START, StateGraph

from data.pipelines import rag
from data.process import rag as process
from data.process.rag import RagConfigError

logger = logging.getLogger("rag.agent")

GRAPH_NAME = "trackflow_rag_agent"

# Nombres de los nodos: constantes para que las aristas, los tests y el trace usen el mismo texto.
RECEIVE_QUESTION = "receive_question"
RETRIEVE = "retrieve"
GENERATE_ANSWER = "generate_answer"
NODES = (RECEIVE_QUESTION, RETRIEVE, GENERATE_ANSWER)

DEFAULT_CHECKPOINTS_DB = process.REPO_ROOT / "data" / "agent" / "checkpoints.sqlite"


# ---------------------------------------------------------------------------
# 1. El estado: lo mínimo que un nodo necesita para hacer su trabajo y decidir el siguiente paso
# ---------------------------------------------------------------------------

ErrorKind = Literal["invalid_question", "misconfigured", "knowledge_base_unavailable", "generation_failed", "internal"]


class AgentError(TypedDict):
    node: str           # el nodo que falló
    kind: ErrorKind     # categoría estable: el endpoint la traduce a un código HTTP
    message: str        # texto claro para el usuario (nunca el texto de la excepción)
    exception: str      # solo el TIPO de excepción, para depurar sin filtrar detalles internos


class AgentState(TypedDict, total=False):
    question: str                     # entrada; receive_question la deja limpia
    context: list[dict[str, Any]]     # salida de retrieve: payload + score de cada chunk
    answer: str                       # salida de generate_answer: el texto que verá el usuario
    error: AgentError                 # solo si un nodo falló; las aristas lo miran para ir a END


# ---------------------------------------------------------------------------
# 2. Los nodos: cada uno llama a UNA función del RAG y devuelve solo las claves que cambia
# ---------------------------------------------------------------------------

USER_MESSAGES: dict[ErrorKind, str] = {
    "misconfigured": "El asistente no está configurado: revisa las variables RAG_* del servidor",
    "knowledge_base_unavailable": "La base de conocimiento no está disponible en este momento",
    "generation_failed": "El modelo de generación no respondió; inténtalo de nuevo",
    "internal": "El asistente falló de forma inesperada; inténtalo de nuevo",
}


def _classify(node: str, error: Exception) -> AgentError:
    """Una excepción → un AgentError con una categoría estable y un mensaje seguro para el usuario."""
    if isinstance(error, ValueError) and node == RECEIVE_QUESTION:
        # Los ValueError de validate_question() son mensajes nuestros y seguros («La pregunta está vacía»).
        return AgentError(node=node, kind="invalid_question", message=str(error), exception="ValueError")
    if isinstance(error, RagConfigError):
        kind: ErrorKind = "misconfigured"
    elif isinstance(error, rag.RagGenerationError):
        kind = "generation_failed"
    elif node == RETRIEVE:
        kind = "knowledge_base_unavailable"    # Qdrant caído, modelo de embeddings sin descargar...
    else:
        kind = "internal"
    return AgentError(node=node, kind=kind, message=USER_MESSAGES[kind], exception=type(error).__name__)


def _records_failures(node: str):
    """Decorador: si el nodo lanza una excepción, la convierte en `{"error": ...}` en el estado.

    Así un fallo no rompe el grafo a medias: queda registrado en el checkpoint del nodo que falló
    (se ve en el trace) y la arista condicional siguiente lleva la corrida a END.
    """
    def decorator(function: Callable[[AgentState], dict]) -> Callable[[AgentState], dict]:
        @wraps(function)
        def wrapper(state: AgentState) -> dict:
            try:
                return function(state)
            except Exception as error:  # noqa: BLE001 - se clasifica y se registra, no se oculta
                failure = _classify(node, error)
                logger.warning("agent_node_failed node=%s kind=%s exception=%s detail=%s",
                               node, failure["kind"], failure["exception"], error)
                return {"error": failure}
        return wrapper
    return decorator


# ---------------------------------------------------------------------------
# 3. Las aristas condicionales: leen el estado y devuelven el NOMBRE de la salida
# ---------------------------------------------------------------------------

def route_after_question(state: AgentState) -> Literal["valid", "failed"]:
    """Pregunta válida → buscar. Pregunta vacía o demasiado larga → terminar sin gastar nada."""
    return "failed" if state.get("error") else "valid"


def route_after_retrieve(state: AgentState) -> Literal["retrieved", "failed"]:
    """La búsqueda terminó (aunque no encontrara nada) → generar. La búsqueda falló → terminar.

    Con 0 chunks también se genera: la regla del hito 24 es que la respuesta SIEMPRE la redacta el
    modelo, que con el contexto vacío dice con honestidad que no tiene esa información.
    """
    return "failed" if state.get("error") else "retrieved"


# ---------------------------------------------------------------------------
# 4. Construir y COMPILAR el grafo
# ---------------------------------------------------------------------------

RetrieveFn = Callable[[str], list[dict[str, Any]]]
GenerateFn = Callable[[str, list[dict[str, Any]]], str]


def build_graph(*, checkpointer=None, retrieve_fn: RetrieveFn | None = None,
                generate_fn: GenerateFn | None = None):
    """Declara nodos y aristas y devuelve el grafo compilado (listo para invoke/stream).

    `retrieve_fn` y `generate_fn` permiten inyectar dobles en los tests (un Qdrant en memoria, un
    LLM falso). Por defecto son rag.retrieve y rag.generate_answer, buscadas al ejecutar el nodo.
    """

    @_records_failures(RECEIVE_QUESTION)
    def receive_question(state: AgentState) -> dict:
        return {"question": rag.validate_question(state.get("question"))}

    @_records_failures(RETRIEVE)
    def retrieve(state: AgentState) -> dict:
        return {"context": (retrieve_fn or rag.retrieve)(state["question"])}

    @_records_failures(GENERATE_ANSWER)
    def generate_answer(state: AgentState) -> dict:
        return {"answer": (generate_fn or rag.generate_answer)(state["question"], state.get("context", []))}

    graph = StateGraph(AgentState)
    graph.add_node(RECEIVE_QUESTION, receive_question)
    graph.add_node(RETRIEVE, retrieve)
    graph.add_node(GENERATE_ANSWER, generate_answer)

    graph.add_edge(START, RECEIVE_QUESTION)
    # El tercer argumento (path_map) declara TODAS las salidas posibles: compile() comprueba que
    # cada destino existe y el diagrama muestra las ramas aunque el grafo no se haya ejecutado.
    graph.add_conditional_edges(RECEIVE_QUESTION, route_after_question, {"valid": RETRIEVE, "failed": END})
    graph.add_conditional_edges(RETRIEVE, route_after_retrieve, {"retrieved": GENERATE_ANSWER, "failed": END})
    graph.add_edge(GENERATE_ANSWER, END)

    # compile() valida la estructura y lanza ValueError si algo no cuadra. Sin compilar no hay invoke().
    return graph.compile(checkpointer=checkpointer, name=GRAPH_NAME)


def open_checkpointer(path: str | Path | None = None):
    """El checkpointer persistente: un SQLite (AGENT_CHECKPOINTS_DB, o data/agent/checkpoints.sqlite).

    `":memory:"` crea uno en memoria (tests). check_same_thread=False porque FastAPI ejecuta cada
    petición en un hilo de su pool; SqliteSaver serializa los accesos con su propio lock.
    """
    from langgraph.checkpoint.sqlite import SqliteSaver

    path = str(path or os.getenv("AGENT_CHECKPOINTS_DB", "").strip() or DEFAULT_CHECKPOINTS_DB)
    if path != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    saver = SqliteSaver(sqlite3.connect(path, check_same_thread=False))
    saver.setup()   # crea las tablas checkpoints y writes si no existen
    return saver


@lru_cache(maxsize=1)
def get_agent():
    """El grafo de producción: compilado UNA vez por proceso, con el checkpointer SQLite."""
    agent = build_graph(checkpointer=open_checkpointer())
    logger.info("agent_compiled graph=%s nodes=%s", GRAPH_NAME, list(NODES))
    return agent


# ---------------------------------------------------------------------------
# 5. Ejecutar y trazar
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class AgentRun:
    run_id: str
    answer: str | None
    error: AgentError | None
    trace: dict[str, Any]


def run(question: str, *, agent=None) -> AgentRun:
    """Ejecuta UNA corrida del grafo y devuelve la respuesta (o el error) junto con su trace.

    Cada corrida tiene su propio thread_id (= run_id): el checkpointer guarda ahí sus checkpoints,
    y con ese id se puede volver a consultar el trace más tarde (get_trace, GET /agent/runs/{id}).
    """
    agent = agent or get_agent()
    run_id = str(uuid.uuid4())
    config = {
        "configurable": {"thread_id": run_id},
        # Si LANGSMITH_TRACING=true (y hay LANGSMITH_API_KEY), LangGraph envía la corrida a LangSmith
        # con este nombre, etiquetas y metadatos. Sin esas variables no sale nada del servidor.
        "run_name": GRAPH_NAME,
        "tags": ["trackflow", "rag-agent"],
        "metadata": {"run_id": run_id},
    }
    started = time.perf_counter()
    # durability="sync": cada checkpoint se escribe ANTES de empezar el siguiente nodo.
    final: AgentState = agent.invoke({"question": question}, config, durability="sync")
    trace = get_trace(run_id, agent=agent)
    logger.info("agent_run run_id=%s status=%s nodes=%s ms=%.0f", run_id, trace["status"],
                trace["nodes"], (time.perf_counter() - started) * 1000)
    return AgentRun(run_id=run_id, answer=final.get("answer"), error=final.get("error"), trace=trace)


def summarize_update(update: dict[str, Any] | None) -> dict[str, Any]:
    """Lo que produjo un nodo, para el trace. El contexto se resume en fuente + sección + score:
    nunca el texto de los chunks (regla del hito 24), que además ya está en la base de conocimiento."""
    summary: dict[str, Any] = {}
    for key, value in (update or {}).items():
        if key == "context":
            summary["context"] = [
                {"source_document": chunk.get("source_document"), "chunk_index": chunk.get("chunk_index"),
                 "section": chunk.get("section"), "score": round(float(chunk.get("score", 0.0)), 3)}
                for chunk in value
            ]
        else:
            summary[key] = value
    return summary


def _ms_between(start: str | None, end: str | None) -> float | None:
    if not start or not end:
        return None
    return round((datetime.fromisoformat(end) - datetime.fromisoformat(start)).total_seconds() * 1000, 1)


def get_trace(run_id: str, *, agent=None) -> dict[str, Any] | None:
    """Reconstruye el trace de una corrida a partir de sus checkpoints. None si no existe.

    get_state_history() devuelve un StateSnapshot por checkpoint (del más nuevo al más viejo).
    En cada snapshot, `tasks` son los nodos que se ejecutaron a continuación y `task.result` lo que
    devolvieron; el siguiente snapshot es el estado ya actualizado. De ahí sale cada paso:
    nodo, orden, salida, momento y duración.
    """
    agent = agent or get_agent()
    history = list(agent.get_state_history({"configurable": {"thread_id": run_id}}))
    if not history:
        return None
    history.reverse()   # del más viejo (input) al más nuevo (estado final)

    steps: list[dict[str, Any]] = []
    for before, after in zip(history, history[1:]):
        for task in before.tasks:
            if task.name == START:
                continue    # el paso «input»: solo copia la entrada al estado, no es un nodo nuestro
            steps.append({
                "step": len(steps) + 1,
                "node": task.name,
                "output": summarize_update(task.result),
                "duration_ms": _ms_between(before.created_at, after.created_at),
                "checkpoint_id": after.config["configurable"]["checkpoint_id"],
            })

    final = history[-1]
    error = final.values.get("error")
    if final.next:
        status = "incomplete"       # quedaron nodos pendientes (p. ej. el proceso murió a mitad)
    elif error:
        status = "failed"
    else:
        status = "completed"
    return {
        "run_id": run_id,
        "graph": GRAPH_NAME,
        "status": status,
        "nodes": [step["node"] for step in steps],
        "steps": steps,
        "checkpoints": len(history),
        "error": error,
        "started_at": history[0].created_at,
        "finished_at": final.created_at,
    }


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main() -> None:
    from dotenv import load_dotenv

    load_dotenv(process.REPO_ROOT / ".env", override=False)
    process._utf8_console()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s")
    parser = argparse.ArgumentParser(description="Agente RAG de TrackFlow (LangGraph)")
    parser.add_argument("question", nargs="?")
    parser.add_argument("--check", action="store_true",
                        help="solo compila el grafo y muestra su diagrama Mermaid (no ejecuta nada)")
    parser.add_argument("--trace", metavar="RUN_ID", help="muestra el trace guardado de una corrida")
    args = parser.parse_args()

    if args.check:
        compiled = build_graph()
        print(f"Grafo '{GRAPH_NAME}' compilado: nodos {list(NODES)}\n")
        print(compiled.get_graph().draw_mermaid())
        return
    if args.trace:
        trace = get_trace(args.trace)
        if trace is None:
            raise SystemExit(f"No hay ninguna corrida con run_id {args.trace}")
        print(json.dumps(trace, ensure_ascii=False, indent=2))
        return
    if not args.question:
        parser.error("indica una pregunta, --check o --trace RUN_ID")

    result = run(args.question)
    print(json.dumps(result.trace, ensure_ascii=False, indent=2))
    print()
    if result.error:
        raise SystemExit(f"No se pudo responder ({result.error['node']}): {result.error['message']}")
    print(result.answer)


if __name__ == "__main__":
    main()
