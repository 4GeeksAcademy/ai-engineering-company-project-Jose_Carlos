"""El asistente de TrackFlow como grafo de LangGraph: RAG + tools en tiempo real (hitos 25, 26 y 27).

    uv run python -m data.pipelines.agent --check                      # compila y dibuja el grafo
    uv run python -m data.pipelines.agent "¿En qué estado está la incidencia 42?"
    uv run python -m data.pipelines.agent --trace <run_id>             # trace de una corrida guardada

No reescribe nada: orquesta las piezas que ya existían (data/pipelines/rag.py para el RAG y, desde el
hito 27, el servidor MCP de TrackFlow para las tools) y deja registrada cada etapa.

    START ─► receive_question ─valid─► route_question ─┬─► retrieve ───────────┐
                   │ failed                            ├─► get_incident ───────┤  (en este orden, solo
                   ▼                                   ├─► list_incidents ─────┤   las que el plan pide)
                  END                                  ├─► get_product_stock ──┤
                                                       └─► generate_answer ◄───┘
                                                    tool falla/no encuentra ─► tool_fallback ─► (siguiente)

* receive_question   valida y limpia la pregunta                       (rag.validate_question)
* route_question     decide qué fuentes hacen falta: RAG, tools o ambos (agent_router.plan_route, un LLM)
* retrieve           busca en la base de conocimiento                  (rag.retrieve)
* get_incident       estado actual de UNA incidencia                   (agent_tools → MCP get_incident)
* list_incidents     incidencias que cumplen unos filtros              (agent_tools → MCP list_incidents)
* get_product_stock  stock actual de un producto                       (agent_tools → MCP search_inventory_products)
* tool_fallback      ruta de recuperación: convierte el fallo de una tool en un aviso honesto
* generate_answer    redacta la respuesta con todo lo anterior         (rag.generate_answer)

Reglas (hito 25): compilar antes de ejecutar, estado mínimo y explícito, trace consultable por corrida.
Reglas (hito 26): las tools leen de los servicios reales y solo leen, tienen timeout, y si fallan la
corrida NO se rompe: pasa por tool_fallback y el modelo dice honestamente qué no pudo confirmar.
Hito 27: los nodos de tool son los mismos (mismo nombre, mismas aristas, mismo enrutador), pero ya no
leen de los servicios en proceso: llaman al servidor MCP como cliente (agent_tools → agent_mcp_client →
langchain-mcp-adapters). Es el ÚNICO camino del agente hacia el Incidents Manager y el inventario.
"""

from __future__ import annotations

import argparse
import json
import logging
import operator
import os
import sqlite3
import time
import uuid
from dataclasses import dataclass
from datetime import datetime
from functools import lru_cache, wraps
from pathlib import Path
from typing import Annotated, Any, Callable, Literal, TypedDict

from langgraph.graph import END, START, StateGraph

from data.pipelines import agent_router, agent_tools, rag
from data.pipelines.agent_tools import GET_INCIDENT, GET_PRODUCT_STOCK, LIST_INCIDENTS, TOOLS
from data.process import rag as process
from data.process.rag import RagConfigError

logger = logging.getLogger("rag.agent")

GRAPH_NAME = "trackflow_rag_agent"

# Nombres de los nodos: constantes para que las aristas, los tests y el trace usen el mismo texto.
RECEIVE_QUESTION = "receive_question"
ROUTE_QUESTION = "route_question"
RETRIEVE = "retrieve"
TOOL_FALLBACK = "tool_fallback"
GENERATE_ANSWER = "generate_answer"
NODES = (RECEIVE_QUESTION, ROUTE_QUESTION, RETRIEVE, *TOOLS, TOOL_FALLBACK, GENERATE_ANSWER)
SOURCE_NODES = (RETRIEVE, *TOOLS)       # los nodos que CONSULTAN una fuente (para el trace)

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
    plan: dict[str, Any]              # route_question: RoutePlan + "source" (llm | default)
    context: list[dict[str, Any]]     # retrieve: payload + score de cada chunk
    # Annotated[..., operator.add] = reducer «añadir»: cada tool AÑADE su resultado a la lista en vez
    # de sustituirla. Sin él, la segunda tool borraría el resultado de la primera.
    tool_results: Annotated[list[dict[str, Any]], operator.add]   # un ToolResult por tool ejecutada
    notices: Annotated[list[str], operator.add]                   # tool_fallback: avisos honestos
    answer: str                       # generate_answer: el texto que verá el usuario
    error: AgentError                 # solo si un nodo falló sin recuperación posible


# ---------------------------------------------------------------------------
# 2. Fallos de nodo (los que SÍ terminan la corrida: pregunta inválida, RAG caído, LLM caído)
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
    """Decorador: si el nodo lanza una excepción, la convierte en `{"error": ...}` en el estado."""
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
# 3. La ruta de recuperación de las tools: un fallo → un aviso honesto, nunca un dato inventado
# ---------------------------------------------------------------------------

def fallback_notice(result: dict[str, Any]) -> str:
    """El aviso que el modelo DEBE incluir cuando una tool no trajo el dato."""
    tool, status, args = result["tool"], result["status"], result.get("input") or {}
    if tool == GET_INCIDENT:
        if status == "not_found":
            return f"No existe ninguna incidencia con el id {args.get('incident_id')} en el gestor de incidencias."
        return (f"No pude confirmar el estado de la incidencia {args.get('incident_id')} ahora mismo: "
                "el gestor de incidencias no respondió.")
    if tool == LIST_INCIDENTS:
        return "No pude consultar las incidencias ahora mismo: el gestor de incidencias no respondió."
    if status == "not_found":
        return f"No encuentro ningún producto que coincida con «{args.get('product')}» en el inventario."
    return f"No pude confirmar el stock de «{args.get('product')}» ahora mismo: el inventario no respondió."


# ---------------------------------------------------------------------------
# 4. Las aristas condicionales: leen el estado y devuelven el NOMBRE de la salida
# ---------------------------------------------------------------------------

def route_after_question(state: AgentState) -> Literal["valid", "failed"]:
    """Pregunta válida → enrutar. Pregunta vacía o demasiado larga → terminar sin gastar nada."""
    return "failed" if state.get("error") else "valid"


def next_step(state: AgentState) -> str:
    """El siguiente paso del plan que aún no se ha hecho. Orden fijo: RAG, tools, generar.

    «Hecho» se deduce del propio estado: `context` existe si retrieve ya corrió, y cada tool deja
    su resultado en `tool_results`. Así no hace falta guardar un contador aparte.
    """
    plan = state.get("plan") or {}
    done = {result["tool"] for result in state.get("tool_results", [])}
    if plan.get("use_rag") and "context" not in state:
        return RETRIEVE
    if plan.get("incident_id") and GET_INCIDENT not in done:
        return GET_INCIDENT
    if plan.get("incident_filters") is not None and LIST_INCIDENTS not in done:
        return LIST_INCIDENTS
    if plan.get("product") and GET_PRODUCT_STOCK not in done:
        return GET_PRODUCT_STOCK
    return GENERATE_ANSWER


def route_after_retrieve(state: AgentState) -> str:
    """Si la base de conocimiento falló, se termina con error (como en el hito 25); si no, sigue el plan."""
    return "failed" if state.get("error") else next_step(state)


def route_after_tool(state: AgentState) -> str:
    """La última tool trajo datos → sigue el plan. No los trajo (fallo, timeout, no existe) → recuperar."""
    last = state["tool_results"][-1]
    return "recover" if last["status"] != "ok" else next_step(state)


# ---------------------------------------------------------------------------
# 5. Construir y COMPILAR el grafo
# ---------------------------------------------------------------------------

RetrieveFn = Callable[[str], list[dict[str, Any]]]
GenerateFn = Callable[..., str]           # (question, context, *, tools) -> str
RouterFn = Callable[[str], "agent_router.RoutePlan"]
ToolFn = Callable[[dict[str, Any]], "agent_tools.ToolResult"]

DEFAULT_TOOL_FNS: dict[str, ToolFn] = {
    GET_INCIDENT: agent_tools.get_incident,
    LIST_INCIDENTS: agent_tools.list_incidents,
    GET_PRODUCT_STOCK: agent_tools.get_product_stock,
}

# Qué argumentos recibe cada tool, sacados del plan del enrutador.
TOOL_ARGS: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] = {
    GET_INCIDENT: lambda plan: {"incident_id": plan["incident_id"]},
    LIST_INCIDENTS: lambda plan: dict(plan["incident_filters"]),
    GET_PRODUCT_STOCK: lambda plan: {"product": plan["product"]},
}

# El orden fijo de los pasos. next_step() nunca vuelve atrás, así que cada nodo solo puede ir a los
# pasos que tiene DETRÁS: cada path_map declara exactamente esos (compile() los valida y el diagrama
# no dibuja caminos imposibles, como get_incident → get_incident).
STEP_ORDER = (RETRIEVE, GET_INCIDENT, LIST_INCIDENTS, GET_PRODUCT_STOCK, GENERATE_ANSWER)


def steps_after(node: str | None) -> dict[str, str]:
    """path_map con los pasos posteriores a `node` (todos si es None)."""
    later = STEP_ORDER if node is None else STEP_ORDER[STEP_ORDER.index(node) + 1:]
    return {step: step for step in later}


def build_graph(*, checkpointer=None, retrieve_fn: RetrieveFn | None = None,
                generate_fn: GenerateFn | None = None, router_fn: RouterFn | None = None,
                tool_fns: dict[str, ToolFn] | None = None):
    """Declara nodos y aristas y devuelve el grafo compilado (listo para invoke/stream).

    Todo es inyectable para los tests: `retrieve_fn`, `generate_fn`, `router_fn` y `tool_fns`
    (por nombre de tool). Por defecto, las funciones reales de rag.py, agent_router y agent_tools.
    """
    tools = {**DEFAULT_TOOL_FNS, **(tool_fns or {})}

    @_records_failures(RECEIVE_QUESTION)
    def receive_question(state: AgentState) -> dict:
        return {"question": rag.validate_question(state.get("question"))}

    def route_question(state: AgentState) -> dict:
        # Sin decorador: un fallo del enrutador NO es un error de la corrida. Ruta de recuperación:
        # el plan por defecto (solo RAG), marcado con source="default" para que se vea en el trace.
        try:
            plan = (router_fn or agent_router.plan_route)(state["question"])
            return {"plan": {**plan.model_dump(mode="json"), "source": "llm"}}
        except Exception as error:  # noqa: BLE001
            logger.warning("agent_router_failed exception=%s detail=%s", type(error).__name__, error)
            default = agent_router.RoutePlan(use_rag=True, reason="plan por defecto: el enrutador falló")
            return {"plan": {**default.model_dump(mode="json"), "source": "default",
                             "router_exception": type(error).__name__}}

    @_records_failures(RETRIEVE)
    def retrieve(state: AgentState) -> dict:
        return {"context": (retrieve_fn or rag.retrieve)(state["question"])}

    def tool_node(name: str):
        def node(state: AgentState) -> dict:
            # Las tools nunca lanzan: devuelven un ToolResult con su status (ok, not_found, ...).
            result = tools[name](TOOL_ARGS[name](state["plan"]))
            return {"tool_results": [result.model_dump(mode="json")]}
        node.__name__ = name
        return node

    def tool_fallback(state: AgentState) -> dict:
        return {"notices": [fallback_notice(state["tool_results"][-1])]}

    @_records_failures(GENERATE_ANSWER)
    def generate_answer(state: AgentState) -> dict:
        plan = state.get("plan") or {}
        # None = no se consultó la base de conocimiento (el prompt lo dice); [] = se consultó y no había nada.
        context = state.get("context", []) if plan.get("use_rag", True) else None
        used_tools = bool(state.get("tool_results"))
        tool_data = {
            "results": [result for result in state.get("tool_results", []) if result["status"] == "ok"],
            "notices": state.get("notices", []),
        } if used_tools else None
        return {"answer": (generate_fn or rag.generate_answer)(state["question"], context, tools=tool_data)}

    graph = StateGraph(AgentState)
    graph.add_node(RECEIVE_QUESTION, receive_question)
    graph.add_node(ROUTE_QUESTION, route_question)
    graph.add_node(RETRIEVE, retrieve)
    for name in TOOLS:
        graph.add_node(name, tool_node(name))
    graph.add_node(TOOL_FALLBACK, tool_fallback)
    graph.add_node(GENERATE_ANSWER, generate_answer)

    graph.add_edge(START, RECEIVE_QUESTION)
    graph.add_conditional_edges(RECEIVE_QUESTION, route_after_question, {"valid": ROUTE_QUESTION, "failed": END})
    graph.add_conditional_edges(ROUTE_QUESTION, next_step, steps_after(None))
    graph.add_conditional_edges(RETRIEVE, route_after_retrieve, {**steps_after(RETRIEVE), "failed": END})
    for name in TOOLS:
        graph.add_conditional_edges(name, route_after_tool, {**steps_after(name), "recover": TOOL_FALLBACK})
    # Tras recuperar, se sigue con lo que quede del plan (lo que hay detrás de la PRIMERA tool).
    graph.add_conditional_edges(TOOL_FALLBACK, next_step, steps_after(GET_INCIDENT))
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
# 6. Ejecutar y trazar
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
    logger.info("agent_run run_id=%s status=%s sources=%s nodes=%s ms=%.0f", run_id, trace["status"],
                trace["sources"], trace["nodes"], (time.perf_counter() - started) * 1000)
    return AgentRun(run_id=run_id, answer=final.get("answer"), error=final.get("error"), trace=trace)


def _tool_summary(result: dict[str, Any]) -> dict[str, Any]:
    """Lo esencial de un ToolResult para el trace: estado, entrada y el dato clave (sin textos largos)."""
    summary = {key: result.get(key) for key in ("tool", "input", "status", "exception", "duration_ms")}
    output = result.get("output")
    if output is None:
        return summary
    if result["tool"] == GET_INCIDENT:
        summary["result"] = {key: output.get(key) for key in ("id", "status", "category", "branch", "updated_at")}
    elif result["tool"] == LIST_INCIDENTS:
        summary["result"] = {"total": output["total"], "by_status": output["by_status"],
                             "ids": [incident["id"] for incident in output["incidents"]]}
    else:
        summary["result"] = [{key: product[key] for key in ("sku", "name", "current_stock", "stock_by_warehouse")}
                             for product in output["products"]]
    return summary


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
        elif key == "tool_results":
            summary["tool_results"] = [_tool_summary(result) for result in value]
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
    nodes = [step["node"] for step in steps]
    return {
        "run_id": run_id,
        "graph": GRAPH_NAME,
        "status": status,
        "route": final.values.get("plan"),                         # la decisión del enrutador
        "sources": [node for node in nodes if node in SOURCE_NODES],  # RAG / tools consultados, en orden
        "notices": final.values.get("notices", []),                 # avisos de la ruta de recuperación
        "nodes": nodes,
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
    parser = argparse.ArgumentParser(description="Agente de TrackFlow (LangGraph): RAG + tools")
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
