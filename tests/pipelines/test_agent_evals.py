"""Evals del agente (hitos 25, 26 y 27): pregunta de entrada → criterio verificable sobre el trace (qué
fuentes se usaron y en qué orden) y sobre la respuesta.

    uv run python -m pytest tests/pipelines/test_agent_evals.py -v                     # offline
    AGENT_EVALS_LIVE=1 uv run python -m pytest tests/pipelines/test_agent_evals.py -v  # con el LLM real

Qué es REAL en cada modo:

                         offline (por defecto)                  live (AGENT_EVALS_LIVE=1)
    documentos           los 4 .md de docs/company-knowledge-base/ (los mismos que indexa setup())
    embeddings           fastembed local (multilingüe)          los del .env (4Geeks)
    Qdrant               en memoria (QdrantClient(":memory:"))  en memoria
    tools                el servidor MCP real (uvicorn) → la API de TrackFlow; solo Logto es simulado
    incidencias          services/api/store.py (TinyDB de pruebas), datos creados como los crea la API
    inventario           services/inventory_service.py sobre SQLite en memoria
    ENRUTADOR            el plan esperado, fijo                 el LLM DECIDE (lo que se evalúa)
    LLM de respuesta     doble que guarda el prompt             el modelo de RAG_GENERATION_MODEL

Offline comprueba la tubería: con esa ruta, se ejecutan esos nodos y el dato correcto llega al
prompt. Desde el hito 27 las tools van por el servidor MCP: que estos evals sigan pasando igual es la
prueba de que la migración no rompió el enrutamiento entre el RAG y las tools. Live comprueba además las dos cosas que dependen del modelo: que el enrutador elige solo la
fuente correcta (sin que la pregunta la nombre) y que la respuesta contiene el dato.
"""

import os
import uuid
from dataclasses import dataclass, field
from functools import partial
from types import SimpleNamespace

import pytest
from dotenv import dotenv_values
from qdrant_client import QdrantClient
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine

import services.database
import services.models  # noqa: F401 - registra las tablas en SQLModel.metadata
from data.pipelines import agent, rag
from data.pipelines.agent_router import RoutePlan
from data.process import rag as process
from services import inventory_service
from services.api import store, user_service
from services.schemas import SKUCreate, StockEntryCreate
from tests.mcp_server.support import (  # noqa: F401 - el servidor MCP real, como fixtures
    agent_via_mcp,
    api_state,
    logto_jwks,
    mcp_server,
    mint_token,
)

LIVE = os.getenv("AGENT_EVALS_LIVE", "").strip().lower() in {"1", "true", "yes"}
RAG_VARIABLES = ("RAG_EMBEDDINGS_PROVIDER", "RAG_EMBEDDING_MODEL", "RAG_GENERATION_MODEL",
                 "RAG_LLM_BASE_URL", "RAG_LLM_API_KEY", "RAG_MIN_SCORE")


class RecordingLLM:
    """Doble del cliente de OpenAI: guarda los mensajes que recibe y contesta siempre lo mismo."""

    def __init__(self):
        self.calls = []
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    def _create(self, **kwargs):
        self.calls.append(kwargs)
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="Respuesta de prueba."))])

    @property
    def prompts(self) -> list[str]:
        return [call["messages"][-1]["content"] for call in self.calls]


# ---------------------------------------------------------------------------
# Entorno: base de conocimiento, incidencias e inventario reales
# ---------------------------------------------------------------------------

@pytest.fixture(scope="module")
def rag_environment():
    """Offline: fastembed y un modelo de chat ficticio. Live: las variables RAG_* del .env."""
    with pytest.MonkeyPatch.context() as patch:
        if LIVE:
            values = dotenv_values(process.REPO_ROOT / ".env")
            for name in RAG_VARIABLES:
                patch.setenv(name, values.get(name) or "")
            if not values.get("RAG_LLM_API_KEY"):
                pytest.fail("AGENT_EVALS_LIVE=1 necesita RAG_LLM_API_KEY en .env")
        else:
            patch.setenv("RAG_EMBEDDINGS_PROVIDER", "fastembed")
            patch.setenv("RAG_EMBEDDING_MODEL", "")
            patch.setenv("RAG_GENERATION_MODEL", "modelo-de-prueba")
            patch.setenv("RAG_MIN_SCORE", "")
        yield


@pytest.fixture(scope="module")
def knowledge_base(rag_environment):
    client = QdrantClient(":memory:")
    process.setup(client=client)        # el mismo setup() del hito 24: chunks + embed() + Qdrant
    return client


@pytest.fixture
def incident():
    """Una incidencia EN CURSO en el gestor de incidencias, creada con su capa de servicio."""
    store.clear_incidents()
    created = store.create_incident({
        "title": "Devolución internacional de un pedido comprado en EE. UU. y devuelto en España",
        "description": "El cliente final quiere devolver en Zaragoza un pedido enviado desde Los Ángeles.",
        "category": "returns_issue", "origin": "customer", "branch": "zaragoza_warehouse", "status": "in_progress",
        "created_at": "2026-12-10T09:00:00+00:00", "updated_at": "2026-12-14T16:30:00+00:00"})
    yield created
    store.clear_incidents()


@pytest.fixture
def inventory(monkeypatch):
    """El inventario real (inventory_service) sobre SQLite en memoria: 120 zapatillas en LA."""
    engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
    SQLModel.metadata.create_all(engine)
    monkeypatch.setattr(services.database, "engine", engine)
    user, _ = user_service.create_user(f"almacen-{uuid.uuid4().hex[:8]}@trackflow.com", "s3cret-password")
    with Session(engine) as db:
        sku = inventory_service.create_sku(db, SKUCreate(
            name="Zapatilla blanca clásica - Talla 42", sku="CLT-SNK-W-42", client_name="PureStep Footwear",
            category="fashion", warehouse="LA"))
        inventory_service.register_entry(db, StockEntryCreate(sku_id=sku.id, quantity=120, reference="PO-1",
                                                              warehouse="LA"), user["id"])
    yield engine
    engine.dispose()


@pytest.fixture
def llm():
    return None if LIVE else RecordingLLM()


def build(knowledge_base, llm, plan: RoutePlan, **tool_fns):
    """El grafo de producción con los servicios reales. Offline, el enrutador devuelve `plan`."""
    return agent.build_graph(
        checkpointer=agent.open_checkpointer(":memory:"),
        retrieve_fn=partial(rag.retrieve, client=knowledge_base),
        generate_fn=partial(rag.generate_answer, llm=llm),
        router_fn=None if LIVE else (lambda question: plan),
        tool_fns=tool_fns or None,
    )


# ---------------------------------------------------------------------------
# Los casos
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class EvalCase:
    id: str
    question: str                         # {incident_id} se sustituye por el id de la incidencia creada
    plan: dict                            # la ruta correcta (offline se usa tal cual; live la decide el LLM).
                                          # "incident_id": INCIDENT = el id de la incidencia creada en el test
    sources: list[str]                    # fuentes consultadas, EN ORDEN: el criterio de enrutamiento
    in_prompt: tuple[str, ...] = ()       # datos que deben llegar al modelo
    live_answer: tuple[str, ...] = ()     # (live) textos que la respuesta debe contener
    doc_source: str | None = None         # source_document que retrieve debe traer
    fallback: bool = False                # se espera la ruta de recuperación
    break_incidents: bool = False         # la API de TrackFlow «no responde» (el MCP devuelve UPSTREAM_UNAVAILABLE)
    extra: dict = field(default_factory=dict)


INCIDENT = object()   # marcador: «el id de la incidencia que crea el fixture»

CASES = [
    # --- Enrutamiento: RAG, no tool ------------------------------------------------------------
    EvalCase(
        id="politica_devoluciones_por_rag",
        question="¿Cuál es la ventana de devolución estándar?",
        plan={"use_rag": True},
        sources=[agent.RETRIEVE],
        doc_source="returns-policy",
        in_prompt=("30 días desde la entrega",),
        live_answer=("30 días", "Fuente: Política de Devoluciones"),
    ),
    EvalCase(
        id="transportista_aragon_por_rag",
        question="¿Qué transportista tiene mejor cobertura en las zonas rurales de Aragón?",
        plan={"use_rag": True},
        sources=[agent.RETRIEVE],
        doc_source="carrier-coverage",
        in_prompt=("SEUR: mejor cobertura en zonas rurales de Aragón",),
        live_answer=("SEUR",),
    ),
    # --- Enrutamiento: tool, no RAG ------------------------------------------------------------
    EvalCase(
        id="estado_incidencia_por_tool",
        question="¿En qué estado está la incidencia {incident_id}?",
        plan={"incident_id": INCIDENT},
        sources=[agent.GET_INCIDENT],
        in_prompt=('"status": "in_progress"', rag.NOT_CONSULTED_CONTEXT),
        live_answer=("en curso",),
    ),
    EvalCase(
        id="stock_producto_por_tool",
        question="¿Tenemos stock de la zapatilla blanca talla 42?",
        plan={"product": "zapatilla blanca talla 42"},
        sources=[agent.GET_PRODUCT_STOCK],
        in_prompt=('"current_stock": 120',),
        live_answer=("120",),
    ),
    # --- Enrutamiento: ambos, en orden ---------------------------------------------------------
    EvalCase(
        id="incidencia_y_politica_ambos",
        question=("La incidencia {incident_id} es una devolución internacional: ¿en qué estado está y "
                  "quién debe gestionarla según nuestra política?"),
        plan={"use_rag": True, "incident_id": INCIDENT},
        sources=[agent.RETRIEVE, agent.GET_INCIDENT],
        in_prompt=('"status": "in_progress"',),
        live_answer=("Sofía Ramos", "en curso"),
    ),
    # --- Ruta de recuperación: el gestor de incidencias no responde ----------------------------
    EvalCase(
        id="fallback_incidencias_caido",
        question="¿En qué estado está la incidencia {incident_id}?",
        plan={"incident_id": INCIDENT},
        sources=[agent.GET_INCIDENT],
        fallback=True,
        break_incidents=True,
        in_prompt=("No pude confirmar el estado de la incidencia",),
        live_answer=("no pude confirmar",),
    ),
]


@pytest.mark.parametrize("case", CASES, ids=[case.id for case in CASES])
def test_eval(case, knowledge_base, llm, incident, inventory, agent_via_mcp):
    question = case.question.format(incident_id=incident["id"])
    plan = RoutePlan(**{key: incident["id"] if value is INCIDENT else value for key, value in case.plan.items()})
    agent_via_mcp.transport.down = case.break_incidents
    result = agent.run(question, agent=build(knowledge_base, llm, plan))
    trace = result.trace

    # 1. Enrutamiento: qué fuentes se consultaron y en qué orden (y ninguna otra).
    assert trace["sources"] == case.sources, trace["route"]
    assert trace["route"]["source"] == "llm"                         # nunca el plan por defecto
    if LIVE and plan.incident_id:
        assert trace["route"]["incident_id"] == incident["id"]

    # 2. La corrida termina SIEMPRE con respuesta, también cuando la tool falla.
    assert trace["status"] == "completed" and result.error is None and result.answer
    assert (agent.TOOL_FALLBACK in trace["nodes"]) == case.fallback
    if case.fallback:
        assert trace["notices"] and "TinyDB" not in str(trace)

    # 3. Lo que trajo el RAG (si se usó).
    if case.doc_source:
        chunks = next(s["output"]["context"] for s in trace["steps"] if s["node"] == agent.RETRIEVE)
        assert case.doc_source in {chunk["source_document"] for chunk in chunks}, chunks

    # 4. Lo que recibió el modelo de respuesta.
    if llm is not None:
        assert len(llm.calls) == 1
        for expected in case.in_prompt:
            assert expected in llm.prompts[0], llm.prompts[0]

    # 5. (live) La respuesta contiene el dato.
    if LIVE:
        for expected in case.live_answer:
            assert expected.lower() in result.answer.lower(), result.answer


def test_eval_out_of_domain_question_still_uses_the_rag_and_says_so(knowledge_base, llm):
    result = agent.run("¿Cuál es la capital de Francia?", agent=build(knowledge_base, llm, RoutePlan(use_rag=True)))
    assert result.trace["sources"] == [agent.RETRIEVE]
    assert next(s["output"]["context"] for s in result.trace["steps"] if s["node"] == agent.RETRIEVE) == []
    if LIVE:
        assert "no tengo esa información" in result.answer.lower()
    else:
        assert rag.EMPTY_CONTEXT in llm.prompts[0]


def test_eval_empty_question_stops_at_the_first_node(knowledge_base, llm):
    result = agent.run("   ", agent=build(knowledge_base, llm, RoutePlan(use_rag=True)))
    assert result.trace["nodes"] == [agent.RECEIVE_QUESTION] and result.error["kind"] == "invalid_question"
    assert not llm or llm.calls == []
