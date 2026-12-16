"""POST /agent/query y GET /agent/runs/{run_id}: el asistente RAG como grafo de LangGraph (hito 25).

    POST /agent/query        {"question": "¿Cuál es la ventana de devolución estándar?"}
    200                      {"run_id": "…", "answer": "La ventana estándar es de 30 días…", "trace": {…}}
    GET  /agent/runs/{id}    el trace guardado de esa corrida (qué nodos, en qué orden, qué produjo cada uno)

- Convive con POST /knowledge/query (hito 24), que sigue llamando a rag.query() directamente.
- Hito 26: el grafo decide solo si usa el RAG, las tools (incidencias, inventario) o ambos; el trace
  lo dice en `route` (la decisión) y `sources` (lo consultado, en orden). Una tool que falla NO es un
  error HTTP: la corrida pasa por tool_fallback y responde 200 con un aviso honesto en `answer`.
- El router NO tiene lógica de negocio: invoca el grafo (agent.run) y traduce su resultado a HTTP.
  Validar la pregunta, buscar, generar y clasificar los fallos es trabajo de los nodos.
- Si un nodo falla, la respuesta es un error claro con el run_id y el nodo, para poder abrir su
  trace; nunca un stack trace ni el texto de la excepción (ese va solo al log del servidor):
      422 invalid_question · 503 misconfigured / knowledge_base_unavailable · 502 generation_failed
      500 internal, o un fallo fuera de los nodos (p. ej. el checkpointer)
- JWT obligatorio, como /knowledge: herramienta interna y cada pregunta cuesta una llamada al LLM.
- `def` (no `async def`): el grafo hace llamadas bloqueantes y FastAPI lo ejecuta en su pool de hilos.
"""

import logging
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field

from data.pipelines import agent
from services.api.security import get_current_user

logger = logging.getLogger("api.agent")

router = APIRouter(prefix="/agent", tags=["agent"])

STATUS_BY_ERROR_KIND = {
    "invalid_question": status.HTTP_422_UNPROCESSABLE_CONTENT,
    "misconfigured": status.HTTP_503_SERVICE_UNAVAILABLE,
    "knowledge_base_unavailable": status.HTTP_503_SERVICE_UNAVAILABLE,
    "generation_failed": status.HTTP_502_BAD_GATEWAY,
    "internal": status.HTTP_500_INTERNAL_SERVER_ERROR,
}
AGENT_UNAVAILABLE = "El agente no pudo ejecutarse; inténtalo de nuevo más tarde"


class AgentQuestion(BaseModel):
    # Solo la forma del cuerpo: que la pregunta no esté vacía ni sea demasiado larga lo decide el
    # nodo receive_question, para que también ese rechazo quede en el trace.
    question: str = Field(..., description="Pregunta en lenguaje natural del account manager.")


class AgentAnswer(BaseModel):
    run_id: str = Field(..., description="Identificador de la corrida: con él se consulta su trace.")
    answer: str = Field(..., description="Respuesta redactada por el modelo a partir de la base de conocimiento.")
    trace: dict[str, Any] = Field(..., description="Nodos ejecutados, en orden, con lo que produjo cada uno.")


@router.post("/query", response_model=AgentAnswer)
def ask_agent(body: AgentQuestion, user: dict = Depends(get_current_user)) -> AgentAnswer:
    """Ejecuta el grafo con la pregunta y devuelve la respuesta junto con su trace."""
    try:
        result = agent.run(body.question)
    except Exception as error:  # noqa: BLE001 - un fallo FUERA de los nodos: grafo, checkpointer...
        logger.exception("agent_run_crashed error=%s", type(error).__name__)
        raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR, {"message": AGENT_UNAVAILABLE})
    if result.error:
        raise HTTPException(
            STATUS_BY_ERROR_KIND.get(result.error["kind"], status.HTTP_500_INTERNAL_SERVER_ERROR),
            {"message": result.error["message"], "kind": result.error["kind"],
             "failed_node": result.error["node"], "run_id": result.run_id},
        )
    logger.info("agent_query user=%s run_id=%s", user.get("id"), result.run_id)
    return AgentAnswer(run_id=result.run_id, answer=result.answer, trace=result.trace)


@router.get("/runs/{run_id}")
def get_agent_run(run_id: str, user: dict = Depends(get_current_user)) -> dict[str, Any]:
    """El trace de una corrida anterior, reconstruido a partir de sus checkpoints."""
    try:
        trace = agent.get_trace(run_id)
    except Exception as error:  # noqa: BLE001
        logger.exception("agent_trace_failed error=%s", type(error).__name__)
        raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR, {"message": AGENT_UNAVAILABLE})
    if trace is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, {"message": f"No hay ninguna corrida con run_id {run_id}"})
    return trace
