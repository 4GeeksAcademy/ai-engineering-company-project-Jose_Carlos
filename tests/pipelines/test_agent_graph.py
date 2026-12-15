"""Tests de la ESTRUCTURA del agente LangGraph (hito 25): compilación, aristas, checkpoints y trace.

Las funciones del RAG se sustituyen por dobles (no hace falta Qdrant ni LLM): aquí se prueba el
grafo, no la calidad de las respuestas (eso son los evals de tests/pipelines/test_agent_evals.py).

    uv run python -m pytest tests/pipelines/test_agent_graph.py -v
"""

import pytest
from langgraph.graph import END, START, StateGraph

from data.pipelines import agent

CHUNK = {"source_document": "returns-policy", "chunk_index": 1, "section": "Política de Devoluciones > Ventana",
         "text": "Ventana de devolución estándar: 30 días desde la entrega.", "score": 0.61234}


def fake_retrieve(question):
    return [CHUNK]


def fake_generate(question, context):
    return f"Respuesta con {len(context)} fragmento(s)."


@pytest.fixture
def graph():
    return agent.build_graph(checkpointer=agent.open_checkpointer(":memory:"),
                             retrieve_fn=fake_retrieve, generate_fn=fake_generate)


# ---------------------------------------------------------------------------
# 1. Compilación: la estructura se valida antes de ejecutar nada
# ---------------------------------------------------------------------------

def test_the_graph_compiles_with_the_expected_nodes_and_branches():
    drawable = agent.build_graph().get_graph()          # sin checkpointer: solo compilar
    assert set(drawable.nodes) == {START, END, *agent.NODES}
    edges = {(edge.source, edge.target, edge.data, edge.conditional) for edge in drawable.edges}
    assert edges == {
        (START, agent.RECEIVE_QUESTION, None, False),
        (agent.RECEIVE_QUESTION, agent.RETRIEVE, "valid", True),
        (agent.RECEIVE_QUESTION, END, "failed", True),
        (agent.RETRIEVE, agent.GENERATE_ANSWER, "retrieved", True),
        (agent.RETRIEVE, END, "failed", True),
        (agent.GENERATE_ANSWER, END, None, False),
    }


def test_compile_rejects_a_broken_structure_before_any_run():
    """Lo que el tech lead pide evitar en producción: compile() lo detecta en tiempo de build."""
    broken = StateGraph(agent.AgentState)
    broken.add_node(agent.RECEIVE_QUESTION, lambda state: {})
    broken.add_edge(START, agent.RECEIVE_QUESTION)
    broken.add_edge(agent.RECEIVE_QUESTION, "retrive")          # errata: ese nodo no existe
    with pytest.raises(ValueError, match="retrive"):
        broken.compile()


def test_routes_read_only_the_error_key():
    assert agent.route_after_question({"question": "¿SLA?"}) == "valid"
    assert agent.route_after_question({"error": {"kind": "invalid_question"}}) == "failed"
    assert agent.route_after_retrieve({"question": "¿SLA?", "context": []}) == "retrieved"   # 0 chunks también genera
    assert agent.route_after_retrieve({"error": {"kind": "knowledge_base_unavailable"}}) == "failed"


def test_the_state_is_minimal_and_has_no_conversation_history():
    assert set(agent.AgentState.__annotations__) == {"question", "context", "answer", "error"}


# ---------------------------------------------------------------------------
# 2. Checkpoints: uno por transición
# ---------------------------------------------------------------------------

def test_a_checkpoint_is_saved_after_every_node(graph):
    result = agent.run("  ¿Cuál es la ventana de devolución?  ", agent=graph)
    history = list(graph.get_state_history({"configurable": {"thread_id": result.run_id}}))
    # input + antes de receive_question + después de cada uno de los 3 nodos
    assert len(history) == result.trace["checkpoints"] == 5
    states_after_each_node = [snapshot.values for snapshot in reversed(history)][2:]
    assert states_after_each_node[0] == {"question": "¿Cuál es la ventana de devolución?"}
    assert states_after_each_node[1]["context"] == [CHUNK]
    assert states_after_each_node[2]["answer"] == "Respuesta con 1 fragmento(s)."


# ---------------------------------------------------------------------------
# 3. Trace: qué nodos, en qué orden, qué produjo cada uno
# ---------------------------------------------------------------------------

def test_the_trace_lists_each_node_in_order_with_its_output(graph):
    result = agent.run("¿Cuál es la ventana de devolución?", agent=graph)
    trace = result.trace
    assert trace["status"] == "completed" and trace["error"] is None
    assert trace["nodes"] == [agent.RECEIVE_QUESTION, agent.RETRIEVE, agent.GENERATE_ANSWER]
    assert [step["step"] for step in trace["steps"]] == [1, 2, 3]
    outputs = [step["output"] for step in trace["steps"]]
    assert outputs[0] == {"question": "¿Cuál es la ventana de devolución?"}
    # El contexto se resume: fuente, sección y score, nunca el texto del chunk.
    assert outputs[1] == {"context": [{"source_document": "returns-policy", "chunk_index": 1,
                                       "section": "Política de Devoluciones > Ventana", "score": 0.612}]}
    assert outputs[2] == {"answer": "Respuesta con 1 fragmento(s)."}
    assert all(step["duration_ms"] is not None and step["checkpoint_id"] for step in trace["steps"])


def test_the_trace_can_be_queried_again_by_run_id(graph):
    result = agent.run("¿Cuál es la ventana de devolución?", agent=graph)
    assert agent.get_trace(result.run_id, agent=graph) == result.trace
    assert agent.get_trace("no-existe", agent=graph) is None


def test_traces_survive_a_restart_with_the_sqlite_checkpointer(tmp_path):
    database = tmp_path / "checkpoints.sqlite"
    first = agent.build_graph(checkpointer=agent.open_checkpointer(database),
                              retrieve_fn=fake_retrieve, generate_fn=fake_generate)
    result = agent.run("¿Cuál es la ventana de devolución?", agent=first)
    first.checkpointer.conn.close()

    after_restart = agent.build_graph(checkpointer=agent.open_checkpointer(database))
    assert agent.get_trace(result.run_id, agent=after_restart) == result.trace
    after_restart.checkpointer.conn.close()


def test_each_run_gets_its_own_thread(graph):
    first = agent.run("¿Primera?", agent=graph)
    second = agent.run("¿Segunda?", agent=graph)
    assert first.run_id != second.run_id
    assert agent.get_trace(first.run_id, agent=graph)["steps"][0]["output"] == {"question": "¿Primera?"}


# ---------------------------------------------------------------------------
# 4. Fallos: quedan en el estado y en el trace, con un mensaje seguro
# ---------------------------------------------------------------------------

def test_a_failing_node_ends_the_run_and_is_recorded_in_the_trace():
    def qdrant_down(question):
        raise ConnectionError("Connection refused: qdrant.internal:6333")

    graph = agent.build_graph(checkpointer=agent.open_checkpointer(":memory:"),
                              retrieve_fn=qdrant_down, generate_fn=fake_generate)
    result = agent.run("¿SLA en Black Friday?", agent=graph)
    assert result.answer is None
    assert result.error == {"node": agent.RETRIEVE, "kind": "knowledge_base_unavailable",
                            "message": "La base de conocimiento no está disponible en este momento",
                            "exception": "ConnectionError"}
    assert result.trace["status"] == "failed"
    assert result.trace["nodes"] == [agent.RECEIVE_QUESTION, agent.RETRIEVE]
    assert "qdrant.internal" not in str(result.trace)
