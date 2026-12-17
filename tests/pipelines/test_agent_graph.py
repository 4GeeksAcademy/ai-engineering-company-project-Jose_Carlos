"""Tests de la ESTRUCTURA del agente LangGraph (hitos 25 y 26): compilación, aristas, enrutamiento,
tools, ruta de recuperación, checkpoints y trace.

El enrutador, la búsqueda y la generación se sustituyen por dobles; las tools son las REALES de
data/pipelines/agent_tools.py con un servidor MCP simulado inyectado (`call_mcp`); las que pasan por el
servidor MCP real están en tests/pipelines/test_agent_tools.py y tests/mcp_server/test_agent_via_mcp.py). Aquí se prueba el grafo, no la calidad de las respuestas
(eso son los evals de tests/pipelines/test_agent_evals.py).

    uv run python -m pytest tests/pipelines/test_agent_graph.py -v
"""

import time
import typing
from functools import partial

import pytest
from langgraph.graph import END, START, StateGraph

from data.pipelines import agent, agent_tools
from data.pipelines.agent_mcp_client import McpToolError
from data.pipelines.agent_router import IncidentFilters, RoutePlan

CHUNK = {"source_document": "returns-policy", "chunk_index": 1, "section": "Política de Devoluciones > Ventana",
         "text": "Ventana de devolución estándar: 30 días desde la entrega.", "score": 0.61234}
INCIDENT = {"id": 7, "title": "Paquete perdido en Zaragoza", "description": "DESCRIPCION-LARGA-QUE-NO-VA-AL-TRACE",
            "category": "lost_parcel", "status": "in_progress", "origin": "customer",
            "branch": "zaragoza_warehouse", "created_at": "2026-12-01T09:00:00+00:00",
            "updated_at": "2026-12-14T10:00:00+00:00"}

FULL_RAG_PATH = [agent.RECEIVE_QUESTION, agent.ROUTE_QUESTION, agent.RETRIEVE, agent.GENERATE_ANSWER]


class RecordingGenerate:
    """Doble de rag.generate_answer: guarda con qué contexto y qué datos de tools se llamó."""

    def __init__(self):
        self.calls = []

    def __call__(self, question, context, *, tools=None):
        self.calls.append({"question": question, "context": context, "tools": tools})
        return "Respuesta de prueba."


def router(**plan):
    return lambda question: RoutePlan(**plan)


def read_incident(incident_id):
    return INCIDENT if incident_id == 7 else None


def hanging_reader(*args):
    time.sleep(2)
    return INCIDENT


def fake_mcp(incident_reader=read_incident):
    """Un servidor MCP simulado: responde como las tools de mcps/trackflow_mcp (structuredContent o error)."""
    def call(tool, args):
        if tool == "get_incident":
            found = incident_reader(args["incident_id"])
            if found is None:
                raise McpToolError("NOT_FOUND", "no existe")
            return found
        if tool == "list_incidents":
            return {"total": 1, "by_status": {"in_progress": 1}, "returned": 1, "incidents": [INCIDENT]}
        return {"matches": 0, "returned": 0, "products": []}
    return call


def make_graph(plan_router, *, generate=None, retrieve=lambda q: [CHUNK], incident_reader=read_incident,
               timeout=None):
    return agent.build_graph(
        checkpointer=agent.open_checkpointer(":memory:"),
        retrieve_fn=retrieve,
        generate_fn=generate or RecordingGenerate(),
        router_fn=plan_router,
        tool_fns={agent.GET_INCIDENT: partial(agent_tools.get_incident, call_mcp=fake_mcp(incident_reader),
                                              timeout=timeout),
                  agent.LIST_INCIDENTS: partial(agent_tools.list_incidents, call_mcp=fake_mcp()),
                  agent.GET_PRODUCT_STOCK: partial(agent_tools.get_product_stock, call_mcp=fake_mcp())},
    )


# ---------------------------------------------------------------------------
# 1. Compilación y estructura
# ---------------------------------------------------------------------------

def test_the_graph_compiles_with_every_node():
    drawable = agent.build_graph().get_graph()          # sin checkpointer: solo compilar
    assert set(drawable.nodes) == {START, END, *agent.NODES}


def test_every_tool_has_an_explicit_recovery_edge_and_no_impossible_paths():
    edges = {(edge.source, edge.target, edge.data) for edge in agent.build_graph().get_graph().edges}
    for tool in agent_tools.TOOLS:
        assert (tool, agent.TOOL_FALLBACK, "recover") in edges
        assert (tool, tool, None) not in edges                      # nunca se repite una tool
    assert (agent.RECEIVE_QUESTION, agent.ROUTE_QUESTION, "valid") in edges
    assert (agent.RECEIVE_QUESTION, END, "failed") in edges
    assert (agent.RETRIEVE, END, "failed") in edges
    assert (agent.GET_PRODUCT_STOCK, agent.GET_INCIDENT, None) not in edges   # el orden no vuelve atrás
    assert (agent.GENERATE_ANSWER, END, None) in edges


def test_compile_rejects_a_broken_structure_before_any_run():
    broken = StateGraph(agent.AgentState)
    broken.add_node(agent.RECEIVE_QUESTION, lambda state: {})
    broken.add_edge(START, agent.RECEIVE_QUESTION)
    broken.add_edge(agent.RECEIVE_QUESTION, "retrive")          # errata: ese nodo no existe
    with pytest.raises(ValueError, match="retrive"):
        broken.compile()


def test_the_state_is_minimal_and_the_lists_accumulate():
    hints = typing.get_type_hints(agent.AgentState, include_extras=True)
    assert set(hints) == {"question", "plan", "context", "tool_results", "notices", "answer", "error"}
    # tool_results y notices AÑADEN (reducer operator.add): una tool no borra lo de la anterior.
    assert hints["tool_results"].__metadata__ == (agent.operator.add,)
    assert hints["notices"].__metadata__ == (agent.operator.add,)


# ---------------------------------------------------------------------------
# 2. Las funciones de ruta
# ---------------------------------------------------------------------------

def test_next_step_follows_the_plan_in_a_fixed_order():
    plan = {"use_rag": True, "incident_id": 7, "incident_filters": None, "product": "zapatilla"}
    assert agent.next_step({"plan": plan}) == agent.RETRIEVE
    assert agent.next_step({"plan": plan, "context": []}) == agent.GET_INCIDENT
    done_incident = [{"tool": agent.GET_INCIDENT, "status": "ok"}]
    assert agent.next_step({"plan": plan, "context": [], "tool_results": done_incident}) == agent.GET_PRODUCT_STOCK
    done_both = done_incident + [{"tool": agent.GET_PRODUCT_STOCK, "status": "ok"}]
    assert agent.next_step({"plan": plan, "context": [], "tool_results": done_both}) == agent.GENERATE_ANSWER


def test_a_tool_without_data_goes_to_the_recovery_route():
    plan = {"use_rag": False, "incident_id": 7, "incident_filters": None, "product": None}
    for status in ("not_found", "unavailable", "invalid_input"):
        assert agent.route_after_tool({"plan": plan, "tool_results": [{"tool": "get_incident", "status": status}]}) == "recover"
    assert agent.route_after_tool({"plan": plan, "tool_results": [{"tool": "get_incident", "status": "ok"}]}) == agent.GENERATE_ANSWER


# ---------------------------------------------------------------------------
# 3. Enrutamiento: RAG, tool o ambos
# ---------------------------------------------------------------------------

def test_a_knowledge_question_uses_only_the_rag():
    generate = RecordingGenerate()
    result = agent.run("¿Ventana de devolución?", agent=make_graph(router(use_rag=True), generate=generate))
    assert result.trace["nodes"] == FULL_RAG_PATH
    assert result.trace["sources"] == [agent.RETRIEVE]
    assert generate.calls[0]["context"] == [CHUNK] and generate.calls[0]["tools"] is None


def test_an_incident_question_uses_only_the_tool():
    generate = RecordingGenerate()
    result = agent.run("¿Estado de la 7?", agent=make_graph(router(incident_id=7), generate=generate))
    assert result.trace["nodes"] == [agent.RECEIVE_QUESTION, agent.ROUTE_QUESTION, agent.GET_INCIDENT, agent.GENERATE_ANSWER]
    assert result.trace["sources"] == [agent.GET_INCIDENT]
    call = generate.calls[0]
    assert call["context"] is None                                  # la base de conocimiento no se consultó
    assert [r["output"]["status"] for r in call["tools"]["results"]] == ["in_progress"]
    assert call["tools"]["notices"] == []


def test_rag_and_several_tools_run_in_order_and_accumulate():
    plan = router(use_rag=True, incident_id=7, incident_filters=IncidentFilters(status="in_progress"))
    generate = RecordingGenerate()
    result = agent.run("La 7 y las que están en curso", agent=make_graph(plan, generate=generate))
    assert result.trace["sources"] == [agent.RETRIEVE, agent.GET_INCIDENT, agent.LIST_INCIDENTS]
    assert [r["tool"] for r in generate.calls[0]["tools"]["results"]] == [agent.GET_INCIDENT, agent.LIST_INCIDENTS]
    assert result.trace["route"]["source"] == "llm"


def test_if_the_router_fails_the_run_recovers_with_the_rag_only():
    def broken_router(question):
        raise TimeoutError("router timeout")

    result = agent.run("¿Algo?", agent=make_graph(broken_router))
    assert result.error is None and result.answer
    assert result.trace["route"]["source"] == "default"
    assert result.trace["route"]["router_exception"] == "TimeoutError"
    assert result.trace["nodes"] == FULL_RAG_PATH


# ---------------------------------------------------------------------------
# 4. Ruta de recuperación: la tool falla y la corrida sigue
# ---------------------------------------------------------------------------

def test_a_tool_timeout_goes_through_the_fallback_and_the_run_completes():
    generate = RecordingGenerate()
    started = time.perf_counter()
    result = agent.run("¿Estado de la 7?", agent=make_graph(router(incident_id=7), generate=generate,
                                                            incident_reader=hanging_reader, timeout=0.2))
    assert time.perf_counter() - started < 1.5                       # no se quedó esperando los 2 s
    assert result.trace["status"] == "completed" and result.error is None
    assert result.trace["nodes"][-3:] == [agent.GET_INCIDENT, agent.TOOL_FALLBACK, agent.GENERATE_ANSWER]
    tool_step = next(step for step in result.trace["steps"] if step["node"] == agent.GET_INCIDENT)
    assert tool_step["output"]["tool_results"][0]["status"] == "unavailable"
    assert tool_step["output"]["tool_results"][0]["exception"] == "TimeoutError"
    notice = "No pude confirmar el estado de la incidencia 7 ahora mismo: el gestor de incidencias no respondió."
    assert result.trace["notices"] == [notice]
    assert generate.calls[0]["tools"] == {"results": [], "notices": [notice]}   # sin datos que inventar


def test_a_missing_ticket_is_reported_as_missing():
    result = agent.run("¿Estado de la 99?", agent=make_graph(router(incident_id=99)))
    assert result.trace["notices"] == ["No existe ninguna incidencia con el id 99 en el gestor de incidencias."]


def test_after_recovering_the_plan_continues_with_the_next_tool():
    plan = router(incident_id=99, product="zapatilla")
    result = agent.run("La 99 y el stock de zapatillas", agent=make_graph(plan))
    assert result.trace["nodes"][2:] == [agent.GET_INCIDENT, agent.TOOL_FALLBACK, agent.GET_PRODUCT_STOCK,
                                         agent.TOOL_FALLBACK, agent.GENERATE_ANSWER]
    assert len(result.trace["notices"]) == 2


def test_a_knowledge_base_failure_still_ends_the_run_with_an_error():
    def qdrant_down(question):
        raise ConnectionError("Connection refused: qdrant.internal:6333")

    result = agent.run("¿SLA?", agent=make_graph(router(use_rag=True), retrieve=qdrant_down))
    assert result.answer is None and result.error["kind"] == "knowledge_base_unavailable"
    assert result.trace["status"] == "failed"
    assert result.trace["nodes"] == [agent.RECEIVE_QUESTION, agent.ROUTE_QUESTION, agent.RETRIEVE]
    assert "qdrant.internal" not in str(result.trace)


def test_an_invalid_question_never_reaches_the_router():
    calls = []
    result = agent.run("   ", agent=make_graph(lambda q: calls.append(q) or RoutePlan(use_rag=True)))
    assert result.trace["nodes"] == [agent.RECEIVE_QUESTION] and calls == []
    assert result.error["kind"] == "invalid_question"


# ---------------------------------------------------------------------------
# 5. Checkpoints y trace
# ---------------------------------------------------------------------------

def test_a_checkpoint_is_saved_after_every_node():
    graph = make_graph(router(use_rag=True))
    result = agent.run("  ¿Ventana de devolución?  ", agent=graph)
    history = list(graph.get_state_history({"configurable": {"thread_id": result.run_id}}))
    # input + antes de receive_question + después de cada uno de los 4 nodos
    assert len(history) == result.trace["checkpoints"] == 6
    states = [snapshot.values for snapshot in reversed(history)][2:]
    # Las claves con reducer (tool_results, notices) existen desde el principio como listas vacías.
    assert states[0] == {"question": "¿Ventana de devolución?", "tool_results": [], "notices": []}
    assert states[1]["plan"]["use_rag"] is True
    assert states[2]["context"] == [CHUNK]
    assert states[3]["answer"] == "Respuesta de prueba."


def test_the_trace_summarises_tool_results_without_long_texts():
    result = agent.run("¿Estado de la 7?", agent=make_graph(router(incident_id=7)))
    step = next(step for step in result.trace["steps"] if step["node"] == agent.GET_INCIDENT)
    summary = step["output"]["tool_results"][0]
    assert summary["result"] == {"id": 7, "status": "in_progress", "category": "lost_parcel",
                                 "branch": "zaragoza_warehouse", "updated_at": "2026-12-14T10:00:00+00:00"}
    assert summary["input"] == {"incident_id": 7} and summary["status"] == "ok"
    assert "DESCRIPCION-LARGA" not in str(result.trace)


def test_the_trace_can_be_queried_again_by_run_id():
    graph = make_graph(router(use_rag=True))
    result = agent.run("¿Ventana de devolución?", agent=graph)
    assert agent.get_trace(result.run_id, agent=graph) == result.trace
    assert agent.get_trace("no-existe", agent=graph) is None


def test_traces_survive_a_restart_with_the_sqlite_checkpointer(tmp_path):
    database = tmp_path / "checkpoints.sqlite"
    first = agent.build_graph(checkpointer=agent.open_checkpointer(database), router_fn=router(use_rag=True),
                              retrieve_fn=lambda q: [CHUNK], generate_fn=RecordingGenerate())
    result = agent.run("¿Ventana de devolución?", agent=first)
    first.checkpointer.conn.close()

    after_restart = agent.build_graph(checkpointer=agent.open_checkpointer(database))
    assert agent.get_trace(result.run_id, agent=after_restart) == result.trace
    after_restart.checkpointer.conn.close()


def test_each_run_gets_its_own_thread():
    graph = make_graph(router(use_rag=True))
    first = agent.run("¿Primera?", agent=graph)
    second = agent.run("¿Segunda?", agent=graph)
    assert first.run_id != second.run_id
    assert agent.get_trace(first.run_id, agent=graph)["steps"][0]["output"] == {"question": "¿Primera?"}
