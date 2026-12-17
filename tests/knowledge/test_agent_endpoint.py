"""POST /agent/query y GET /agent/runs/{run_id} (hito 25): el router solo invoca el grafo.

get_agent() se sustituye por un grafo compilado con dobles de retrieve y generate_answer: aquí se
prueba el contrato HTTP (respuesta, trace y errores), no la calidad del RAG.
"""

import pytest

from data.pipelines import agent
from data.pipelines.agent_router import RoutePlan

CHUNK = {"source_document": "returns-policy", "chunk_index": 1, "section": "Política de Devoluciones > Ventana",
         "text": "TEXTO-DEL-CHUNK-QUE-NO-DEBE-SALIR", "score": 0.6}
ANSWER = "La ventana estándar es de 30 días desde la entrega.\nFuente: Política de Devoluciones"


def use_graph(monkeypatch, *, retrieve_fn=lambda q: [CHUNK], generate_fn=lambda q, c, **kwargs: ANSWER,
              router_fn=lambda q: RoutePlan(use_rag=True), tool_fns=None):
    graph = agent.build_graph(checkpointer=agent.open_checkpointer(":memory:"), retrieve_fn=retrieve_fn,
                              generate_fn=generate_fn, router_fn=router_fn, tool_fns=tool_fns)
    monkeypatch.setattr(agent, "get_agent", lambda: graph)
    return graph


def raises(error):
    def function(*args, **kwargs):
        raise error
    return function


def test_returns_the_answer_the_run_id_and_the_trace(client, monkeypatch):
    use_graph(monkeypatch)
    response = client.post("/agent/query", json={"question": "¿Cuál es la ventana de devolución estándar?"})
    assert response.status_code == 200
    body = response.json()
    assert body["answer"] == ANSWER
    assert body["trace"]["run_id"] == body["run_id"]
    assert body["trace"]["nodes"] == ["receive_question", "route_question", "retrieve", "generate_answer"]
    assert body["trace"]["sources"] == ["retrieve"]
    assert "TEXTO-DEL-CHUNK" not in response.text     # el texto de los chunks no sale


def test_the_trace_of_a_run_can_be_fetched_later(client, monkeypatch):
    use_graph(monkeypatch)
    run = client.post("/agent/query", json={"question": "¿SLA?"}).json()
    response = client.get(f"/agent/runs/{run['run_id']}")
    assert response.status_code == 200
    assert response.json() == run["trace"]


def test_unknown_run_is_a_404(client, monkeypatch):
    use_graph(monkeypatch)
    assert client.get("/agent/runs/no-existe").status_code == 404


def test_requires_a_session(anon_client, monkeypatch):
    use_graph(monkeypatch)
    assert anon_client.post("/agent/query", json={"question": "¿SLA?"}).status_code == 401
    assert anon_client.get("/agent/runs/x").status_code == 401


@pytest.mark.parametrize("body", [{}, {"pregunta": "¿SLA?"}, {"question": 3}])
def test_rejects_malformed_bodies(client, monkeypatch, body):
    use_graph(monkeypatch)
    assert client.post("/agent/query", json=body).status_code == 422


@pytest.mark.parametrize("question", ["   ", "x" * 1001])
def test_invalid_question_is_rejected_by_the_first_node(client, monkeypatch, question):
    use_graph(monkeypatch)
    response = client.post("/agent/query", json={"question": question})
    assert response.status_code == 422
    detail = response.json()["detail"]
    assert detail["kind"] == "invalid_question" and detail["failed_node"] == "receive_question"
    trace = client.get(f"/agent/runs/{detail['run_id']}").json()
    assert trace["nodes"] == ["receive_question"] and trace["status"] == "failed"


@pytest.mark.parametrize("kwargs, code, node", [
    ({"retrieve_fn": raises(ConnectionError("Qdrant no responde en qdrant.internal"))}, 503, "retrieve"),
    ({"generate_fn": raises(agent.rag.RagGenerationError("timeout en llm.4geeks.ai"))}, 502, "generate_answer"),
    ({"generate_fn": raises(agent.RagConfigError("Falta RAG_GENERATION_MODEL"))}, 503, "generate_answer"),
    ({"generate_fn": raises(KeyError("bug"))}, 500, "generate_answer"),
])
def test_a_failing_node_is_a_clear_error_never_a_stack_trace(client, monkeypatch, kwargs, code, node):
    use_graph(monkeypatch, **kwargs)
    response = client.post("/agent/query", json={"question": "¿SLA en Black Friday?"})
    assert response.status_code == code
    detail = response.json()["detail"]
    assert detail["failed_node"] == node and detail["message"] and detail["run_id"]
    for leaked in ("Traceback", "qdrant.internal", "llm.4geeks.ai", "RAG_GENERATION_MODEL", "bug"):
        assert leaked not in response.text


def test_a_crash_outside_the_nodes_is_a_clear_500(client, monkeypatch):
    monkeypatch.setattr(agent, "run", raises(RuntimeError("database is locked")))
    response = client.post("/agent/query", json={"question": "¿SLA?"})
    assert response.status_code == 500
    assert response.json() == {"detail": {"message": "El agente no pudo ejecutarse; inténtalo de nuevo más tarde"}}


def test_a_failing_tool_is_not_an_http_error_but_an_honest_answer(client, monkeypatch):
    """Hito 26: si el gestor de incidencias (desde el hito 27, el servidor MCP) no responde, la corrida pasa
    por tool_fallback y es un 200."""
    from functools import partial

    from data.pipelines import agent_tools

    prompts = []

    def generate(question, context, *, tools=None):
        prompts.append(tools)
        return "No pude confirmar el estado de la incidencia 7 ahora mismo."

    use_graph(monkeypatch, generate_fn=generate, router_fn=lambda q: RoutePlan(incident_id=7),
              tool_fns={agent.GET_INCIDENT: partial(agent_tools.get_incident,
                                                    call_mcp=raises(ConnectionError("TinyDB bloqueado")))})
    response = client.post("/agent/query", json={"question": "¿En qué estado está la incidencia 7?"})
    assert response.status_code == 200
    body = response.json()
    assert body["trace"]["sources"] == ["get_incident"]
    assert body["trace"]["nodes"][-2:] == ["tool_fallback", "generate_answer"]
    assert prompts[0]["results"] == [] and "No pude confirmar" in prompts[0]["notices"][0]
    assert "TinyDB bloqueado" not in response.text
