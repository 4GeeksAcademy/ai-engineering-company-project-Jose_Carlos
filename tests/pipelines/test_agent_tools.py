"""Tests de las tools del agente (hitos 26 y 27) contra los servicios REALES, ahora A TRAVÉS DEL SERVIDOR MCP.

Hito 27: las tools ya no leen en proceso. Cada test pasa por el camino de producción:
agent_tools → agent_mcp_client (langchain-mcp-adapters) → servidor MCP (uvicorn, con token OAuth) →
API de TrackFlow → TinyDB / SQLite. Las fixtures del servidor MCP vienen de tests/mcp_server/support.py.

- Incidencias: el TinyDB de pruebas de tests/conftest.py, escrito con services/api/store.py (lo mismo
  que escribe POST /api/incidents).
- Inventario: services/inventory_service.py sobre un SQLite en memoria con los modelos reales; se
  sustituye `services.database.engine` (el de Supabase) por ese SQLite, y la API lo usa en get_db.

Nada de datos inventados en las tools: los datos de cada test se crean con los servicios, como los
crearía la aplicación.

    uv run python -m pytest tests/pipelines/test_agent_tools.py -v
"""

import ast
import inspect
import time
import uuid

import pytest
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine

import services.database
import services.models  # noqa: F401 - registra las tablas en SQLModel.metadata
from data.pipelines import agent, agent_mcp_client, agent_router, agent_tools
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

INCIDENT = {"title": "Paquete perdido en Zaragoza", "description": "El cliente no recibió el pedido 123.",
            "category": "lost_parcel", "origin": "customer", "branch": "zaragoza_warehouse", "status": "open",
            "created_at": "2026-12-01T09:00:00+00:00", "updated_at": "2026-12-01T09:00:00+00:00"}


@pytest.fixture(autouse=True)
def through_mcp(agent_via_mcp):
    """Todas las tools de este módulo llegan a los servicios por el servidor MCP."""
    yield agent_via_mcp


@pytest.fixture(autouse=True)
def empty_incidents():
    store.clear_incidents()
    yield
    store.clear_incidents()


@pytest.fixture
def incident():
    return store.create_incident(dict(INCIDENT))


@pytest.fixture
def inventory(monkeypatch):
    """El inventario real (inventory_service) sobre un SQLite en memoria, con dos productos con stock."""
    engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
    SQLModel.metadata.create_all(engine)
    monkeypatch.setattr(services.database, "engine", engine)
    user, _ = user_service.create_user(f"almacen-{uuid.uuid4().hex[:8]}@trackflow.com", "s3cret-password")
    with Session(engine) as db:
        for name, code, warehouse, units in [("Zapatilla blanca clásica - Talla 42", "CLT-SNK-W-42", "LA", 120),
                                             ("Camiseta algodón azul - Talla M", "CLT-TSH-B-M", "ZGZ", 0)]:
            sku = inventory_service.create_sku(db, SKUCreate(name=name, sku=code, client_name="PureStep Footwear",
                                                             category="fashion", warehouse=warehouse))
            if units:
                inventory_service.register_entry(db, StockEntryCreate(sku_id=sku.id, quantity=units, reference="PO-1",
                                                                      warehouse=warehouse), user["id"])
    yield engine
    engine.dispose()


# ---------------------------------------------------------------------------
# get_incident
# ---------------------------------------------------------------------------

def test_get_incident_reads_the_real_incident_with_the_public_contract(incident):
    result = agent_tools.get_incident({"incident_id": incident["id"]})
    assert result.status == "ok" and result.input == {"incident_id": incident["id"]}
    assert result.output == {**INCIDENT, "id": incident["id"]}           # los campos de IncidentRead, ni uno más


def test_get_incident_always_returns_the_current_state(incident):
    store.update_incident(incident["id"], {"status": "in_progress", "updated_at": "2026-12-15T10:00:00+00:00"})
    assert agent_tools.get_incident({"incident_id": incident["id"]}).output["status"] == "in_progress"


def test_get_incident_reports_a_missing_ticket():
    result = agent_tools.get_incident({"incident_id": 999})
    assert result.status == "not_found" and result.output is None


@pytest.mark.parametrize("args", [{"incident_id": 0}, {"incident_id": "cuarenta"}, {}, {"incident_id": 1, "x": 1}])
def test_get_incident_rejects_invalid_input_without_calling_the_service(args):
    calls = []
    result = agent_tools.get_incident(args, call_mcp=lambda tool, arguments: calls.append(arguments))
    assert result.status == "invalid_input" and calls == []


# ---------------------------------------------------------------------------
# list_incidents
# ---------------------------------------------------------------------------

def test_list_incidents_filters_and_counts_in_real_time():
    for branch, status, day in [("zaragoza_warehouse", "open", 1), ("zaragoza_office", "open", 2),
                                ("la_warehouse", "open", 3), ("zaragoza_warehouse", "resolved", 4)]:
        store.create_incident({**INCIDENT, "branch": branch, "status": status,
                               "created_at": f"2026-12-0{day}T09:00:00+00:00"})
    result = agent_tools.list_incidents({"status": "open", "branches": ["zaragoza_warehouse", "zaragoza_office"]})
    assert result.status == "ok"
    assert result.output["total"] == 2 and result.output["by_status"] == {"open": 2}
    assert [i["branch"] for i in result.output["incidents"]] == ["zaragoza_office", "zaragoza_warehouse"]  # recientes primero
    assert "description" not in result.output["incidents"][0]


def test_list_incidents_with_no_matches_is_a_valid_answer():
    result = agent_tools.list_incidents({"status": "discarded"})
    assert result.status == "ok" and result.output["total"] == 0


def test_list_incidents_lists_at_most_ten_but_counts_all():
    for day in range(1, 13):
        store.create_incident({**INCIDENT, "created_at": f"2026-11-{day:02d}T09:00:00+00:00"})
    result = agent_tools.list_incidents({})
    assert result.output["total"] == 12 and len(result.output["incidents"]) == agent_tools.MAX_LISTED_INCIDENTS


def test_list_incidents_rejects_unknown_filter_values():
    assert agent_tools.list_incidents({"status": "abierta"}).status == "invalid_input"
    assert agent_tools.list_incidents({"branches": ["zaragoza"]}).status == "invalid_input"


# ---------------------------------------------------------------------------
# get_product_stock
# ---------------------------------------------------------------------------

def test_get_product_stock_reads_the_real_inventory(inventory):
    result = agent_tools.get_product_stock({"product": "zapatilla blanca 42"})
    assert result.status == "ok" and result.output["matches"] == 1
    product = result.output["products"][0]
    assert product["sku"] == "CLT-SNK-W-42" and product["current_stock"] == 120
    assert product["stock_by_warehouse"] == {"LA": 120, "ZGZ": 0}


def test_get_product_stock_ignores_case_and_accents_and_accepts_the_sku_code(inventory):
    assert agent_tools.get_product_stock({"product": "CAMISETA ALGODON"}).output["products"][0]["current_stock"] == 0
    assert agent_tools.get_product_stock({"product": "clt-tsh-b-m"}).output["matches"] == 1


def test_get_product_stock_reports_an_unknown_product(inventory):
    assert agent_tools.get_product_stock({"product": "patinete eléctrico"}).status == "not_found"


# ---------------------------------------------------------------------------
# Fallos y timeout: siempre un ToolResult, nunca una excepción
# ---------------------------------------------------------------------------

def test_a_broken_service_is_reported_as_unavailable_without_its_message():
    def broken(tool, arguments):
        raise ConnectionError("could not connect to aws-0-eu.pooler.supabase.com")

    result = agent_tools.get_product_stock({"product": "zapatilla"}, call_mcp=broken)
    assert result.status == "unavailable" and result.exception == "ConnectionError"
    assert "supabase" not in result.model_dump_json()


def test_a_slow_service_hits_the_timeout(monkeypatch):
    monkeypatch.setenv("AGENT_TOOL_TIMEOUT_SECONDS", "0.2")
    started = time.perf_counter()
    result = agent_tools.get_incident({"incident_id": 1}, call_mcp=lambda tool, arguments: time.sleep(2))
    assert time.perf_counter() - started < 1
    assert result.status == "unavailable" and result.exception == "TimeoutError"


def test_the_default_timeout_is_four_seconds(monkeypatch):
    monkeypatch.delenv("AGENT_TOOL_TIMEOUT_SECONDS", raising=False)
    assert agent_tools.tool_timeout_seconds() == 4.0


# ---------------------------------------------------------------------------
# Solo lectura
# ---------------------------------------------------------------------------

def test_the_tools_only_call_read_only_mcp_tools():
    """Recorre agent_tools: cada llamada al servidor MCP (_call) usa una tool de READ_ONLY_MCP_TOOLS."""
    tree = ast.parse(inspect.getsource(agent_tools))
    constants = {name: value for name, value in vars(agent_tools).items() if isinstance(value, str)}
    called = {constants[node.args[1].id] for node in ast.walk(tree)
              if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "_call"}
    assert called == agent_tools.READ_ONLY_MCP_TOOLS == {"get_incident", "list_incidents", "search_inventory_products"}


@pytest.mark.parametrize("module", [agent, agent_tools, agent_router, agent_mcp_client])
def test_the_agent_has_no_other_path_to_the_services(module):
    """Hito 27: ni el grafo ni sus tools importan la capa de datos. El único camino es el servidor MCP."""
    tree = ast.parse(inspect.getsource(module))
    imported = {alias.name for node in ast.walk(tree) if isinstance(node, ast.Import) for alias in node.names}
    imported |= {f"{node.module}.{alias.name}" for node in ast.walk(tree)
                 if isinstance(node, ast.ImportFrom) and node.module for alias in node.names}
    forbidden = ("services.api.store", "services.inventory_service", "services.database", "services.api.incident_service")
    assert not [name for name in imported if name.startswith(forbidden)]
    assert not hasattr(agent_tools, "_read_incident") and not hasattr(agent_tools, "READ_ONLY_FUNCTIONS")


def test_running_every_tool_leaves_the_data_unchanged(incident, inventory):
    before_incidents = store.get_all_incidents()
    with Session(inventory) as db:
        before_stock = [sku.model_dump() for sku in inventory_service.list_skus(db)]
    agent_tools.get_incident({"incident_id": incident["id"]})
    agent_tools.list_incidents({"status": "open"})
    agent_tools.get_product_stock({"product": "zapatilla"})
    assert store.get_all_incidents() == before_incidents
    with Session(inventory) as db:
        assert [sku.model_dump() for sku in inventory_service.list_skus(db)] == before_stock
