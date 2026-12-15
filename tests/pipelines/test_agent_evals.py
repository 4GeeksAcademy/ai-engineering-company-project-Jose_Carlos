"""Evals del agente LangGraph (hito 25): pregunta de entrada → criterio verificable sobre el trace y
sobre la respuesta.

    uv run python -m pytest tests/pipelines/test_agent_evals.py -v                     # offline
    AGENT_EVALS_LIVE=1 uv run python -m pytest tests/pipelines/test_agent_evals.py -v  # con el LLM real

Qué es REAL en cada modo:

                         offline (por defecto)                  live (AGENT_EVALS_LIVE=1)
    documentos           los 4 .md de docs/company-knowledge-base/ (los mismos que indexa setup())
    chunking / setup()   real                                   real
    embeddings           fastembed local (multilingüe)          los del .env (4Geeks)
    Qdrant               en memoria (QdrantClient(":memory:"))  en memoria
    LLM                  doble que guarda el prompt             el modelo de RAG_GENERATION_MODEL

En offline no hay red ni coste: se comprueba que el dato correcto LLEGA al modelo (en el trace y en
el prompt). En live, además, que la respuesta redactada lo contiene.
"""

import os
from dataclasses import dataclass, field
from functools import partial
from types import SimpleNamespace

import pytest
from dotenv import dotenv_values
from qdrant_client import QdrantClient

from data.pipelines import agent, rag
from data.process import rag as process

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
# Entorno de los evals: la base de conocimiento real, indexada en un Qdrant en memoria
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
def llm():
    return None if LIVE else RecordingLLM()


@pytest.fixture
def graph(knowledge_base, llm):
    return agent.build_graph(
        checkpointer=agent.open_checkpointer(":memory:"),
        retrieve_fn=partial(rag.retrieve, client=knowledge_base),
        generate_fn=partial(rag.generate_answer, llm=llm),
    )


# ---------------------------------------------------------------------------
# Los casos
# ---------------------------------------------------------------------------

FULL_PATH = [agent.RECEIVE_QUESTION, agent.RETRIEVE, agent.GENERATE_ANSWER]


@dataclass(frozen=True)
class EvalCase:
    id: str
    question: str
    nodes: list[str]                      # nodos que deben ejecutarse, en este orden
    status: str = "completed"
    sources: set[str] = field(default_factory=set)   # source_document que retrieve DEBE traer
    section: str | None = None            # una sección que debe estar entre las recuperadas
    fact: str | None = None               # dato de la base de conocimiento que debe llegar al prompt
    live_answer: tuple[str, ...] = ()     # (live) textos que la respuesta del modelo debe contener
    error_kind: str | None = None


CASES = [
    # Anclaje en la base de conocimiento: una política conocida devuelve el dato exacto del documento.
    EvalCase(
        id="politica_devoluciones_anclada",
        question="¿Cuál es la ventana de devolución estándar?",
        nodes=FULL_PATH,
        sources={"returns-policy"},
        section="Política de Devoluciones > Ventana de devolución estándar",
        fact="30 días desde la entrega",
        live_answer=("30 días", "Fuente: Política de Devoluciones"),
    ),
    EvalCase(
        id="transportista_aragon_rural",
        question="¿Qué transportista tiene mejor cobertura en las zonas rurales de Aragón?",
        nodes=FULL_PATH,
        sources={"carrier-coverage"},
        section="Cobertura de Transportistas > España (Zaragoza)",
        fact="SEUR: mejor cobertura en zonas rurales de Aragón",
        live_answer=("SEUR",),
    ),
    # Fuera de dominio: no se recupera nada, pero el modelo IGUAL responde (regla del hito 24).
    EvalCase(
        id="fuera_de_dominio_sin_contexto",
        question="¿Cuál es la capital de Francia?",
        nodes=FULL_PATH,
        sources=set(),
        fact=rag.EMPTY_CONTEXT,
        live_answer=("No tengo esa información",),
    ),
    # Entrada inválida: el grafo corta en el primer nodo, sin buscar ni gastar una llamada al LLM.
    EvalCase(
        id="pregunta_vacia_corta_en_el_primer_nodo",
        question="   ",
        nodes=[agent.RECEIVE_QUESTION],
        status="failed",
        error_kind="invalid_question",
    ),
]


def retrieved(trace) -> list[dict]:
    return next((step["output"].get("context", []) for step in trace["steps"] if step["node"] == agent.RETRIEVE), [])


@pytest.mark.parametrize("case", CASES, ids=[case.id for case in CASES])
def test_eval(case, graph, llm):
    result = agent.run(case.question, agent=graph)
    trace = result.trace

    # 1. El camino: qué nodos se ejecutaron y en qué orden.
    assert trace["nodes"] == case.nodes, trace
    assert trace["status"] == case.status, trace

    # 2. Errores esperados (y que no se gastó nada después del nodo que falló).
    if case.error_kind:
        assert result.error["kind"] == case.error_kind and result.answer is None
        assert not llm or llm.calls == []
        return
    assert result.error is None and result.answer

    # 3. Lo que produjo retrieve: las fuentes correctas, o ninguna.
    chunks = retrieved(trace)
    found_sources = {chunk["source_document"] for chunk in chunks}
    if case.sources:
        assert case.sources <= found_sources, chunks
    else:
        assert chunks == [], chunks
    if case.section:
        assert case.section in {chunk["section"] for chunk in chunks}, chunks

    # 4. Lo que recibió generate_answer: el dato de la base de conocimiento estaba en el prompt.
    if llm is not None:
        assert len(llm.calls) == 1
        assert case.fact in llm.prompts[0]

    # 5. (live) La respuesta del modelo contiene el dato, citado tal cual.
    if LIVE:
        for expected in case.live_answer:
            assert expected.lower() in result.answer.lower(), result.answer


def test_eval_llm_failure_is_reported_by_the_generate_node(knowledge_base):
    """Si el LLM no responde, el trace dice que la búsqueda SÍ funcionó y que falló la generación."""
    broken_llm = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(
        create=lambda **kwargs: (_ for _ in ()).throw(TimeoutError("read timeout llm.4geeks.ai")))))
    graph = agent.build_graph(checkpointer=agent.open_checkpointer(":memory:"),
                              retrieve_fn=partial(rag.retrieve, client=knowledge_base),
                              generate_fn=partial(rag.generate_answer, llm=broken_llm))
    result = agent.run("¿Cuál es la ventana de devolución estándar?", agent=graph)
    assert result.trace["nodes"] == FULL_PATH
    assert result.trace["status"] == "failed"
    assert {c["source_document"] for c in retrieved(result.trace)} >= {"returns-policy"}
    assert result.error["node"] == agent.GENERATE_ANSWER and result.error["kind"] == "generation_failed"
    assert "4geeks" not in str(result.trace)
