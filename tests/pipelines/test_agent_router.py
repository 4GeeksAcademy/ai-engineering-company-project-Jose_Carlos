"""Tests del enrutador (hito 26) y de cómo llegan los datos de las tools al prompt.

El LLM se sustituye por un doble: aquí se prueba el CONTRATO (qué se le pide al modelo y cómo se
valida lo que devuelve). Si el modelo elige bien la ruta lo miden los evals en modo live.

    uv run python -m pytest tests/pipelines/test_agent_router.py -v
"""

from types import SimpleNamespace

import pytest

from data.pipelines import agent_router, rag
from data.pipelines.agent_router import RoutePlan, RouterError, parse_plan
from data.process.rag import RagConfigError


class FakeLLM:
    def __init__(self, content='{"use_rag": true}', error=None):
        self.content, self.error, self.calls = content, error, []
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    def _create(self, **kwargs):
        self.calls.append(kwargs)
        if self.error:
            raise self.error
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=self.content))])


@pytest.fixture
def chat_model(monkeypatch):
    monkeypatch.setenv("RAG_GENERATION_MODEL", "modelo-de-chat")


# ---------------------------------------------------------------------------
# El plan: validación con Pydantic
# ---------------------------------------------------------------------------

def test_a_valid_plan_is_parsed_into_typed_fields():
    plan = parse_plan('{"use_rag": false, "incident_id": 42, "incident_filters": null, "product": null, "reason": "ticket"}')
    assert plan == RoutePlan(use_rag=False, incident_id=42, reason="ticket")


def test_code_fences_around_the_json_are_tolerated():
    assert parse_plan('```json\n{"product": "zapatilla"}\n```').product == "zapatilla"


def test_an_empty_plan_falls_back_to_the_rag():
    assert parse_plan('{"use_rag": false}').use_rag is True


def test_filters_are_validated_against_the_incident_manager_values():
    plan = parse_plan('{"incident_filters": {"status": "open", "branches": ["zaragoza_warehouse", "zaragoza_office"]}}')
    assert plan.incident_filters.branches == ["zaragoza_warehouse", "zaragoza_office"]
    assert plan.use_rag is False


@pytest.mark.parametrize("raw", ["no es json", '{"incident_id": 0}', '{"incident_filters": {"status": "abierta"}}',
                                 '{"product": "x"}', ""])
def test_an_invalid_plan_is_a_router_error(raw):
    with pytest.raises(RouterError):
        parse_plan(raw)


# ---------------------------------------------------------------------------
# La llamada al modelo
# ---------------------------------------------------------------------------

def test_the_router_asks_for_json_with_temperature_zero(chat_model):
    llm = FakeLLM('{"incident_id": 7}')
    assert agent_router.plan_route("¿Estado de la 7?", llm=llm).incident_id == 7
    call = llm.calls[0]
    assert call["model"] == "modelo-de-chat" and call["temperature"] == 0
    assert call["response_format"] == {"type": "json_object"}
    assert call["messages"][0]["content"] == agent_router.ROUTER_PROMPT
    assert call["messages"][1] == {"role": "user", "content": "¿Estado de la 7?"}


def test_the_prompt_lists_every_value_the_tools_accept():
    for value in ("zaragoza_warehouse", "in_progress", "lost_parcel", "incident_id", "product", "use_rag"):
        assert value in agent_router.ROUTER_PROMPT


def test_a_failing_model_is_a_router_error(chat_model):
    with pytest.raises(RouterError):
        agent_router.plan_route("¿?", llm=FakeLLM(error=TimeoutError("read timeout")))


def test_without_a_chat_model_the_router_cannot_run(monkeypatch):
    monkeypatch.setenv("RAG_GENERATION_MODEL", "")
    with pytest.raises(RagConfigError):
        agent_router.plan_route("¿?", llm=FakeLLM())


# ---------------------------------------------------------------------------
# Los datos de las tools en el prompt de generación (data/pipelines/rag.py)
# ---------------------------------------------------------------------------

def test_without_tools_the_prompt_is_exactly_the_one_from_hito_24():
    system, user = rag.build_messages("¿SLA?", [])
    assert system["content"] == rag.SYSTEM_PROMPT
    assert "DATOS EN TIEMPO REAL" not in user["content"]


def test_tool_data_and_notices_reach_the_prompt():
    tools = {"results": [{"tool": "get_incident", "input": {"incident_id": 7},
                          "output": {"id": 7, "status": "in_progress"}}],
             "notices": ["No pude confirmar el stock de «zapatilla» ahora mismo: el inventario no respondió."]}
    system, user = rag.build_messages("¿La 7?", None, tools)
    assert system["content"] == rag.SYSTEM_PROMPT + rag.TOOLS_PROMPT
    assert rag.NOT_CONSULTED_CONTEXT in user["content"]
    assert '"status": "in_progress"' in user["content"]
    assert "AVISOS (inclúyelos en la respuesta):\n- No pude confirmar el stock" in user["content"]


def test_a_failed_tool_leaves_no_data_to_invent_from():
    _, user = rag.build_messages("¿La 7?", None, {"results": [], "notices": ["No pude confirmar..."]})
    assert "(ninguna consulta en tiempo real devolvió datos)" in user["content"]
