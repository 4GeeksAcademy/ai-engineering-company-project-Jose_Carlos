"""El servidor MCP de punta a punta (hito 27): OAuth, discovery, tools, permisos, solo lectura y auditoría.

    uv run python -m pytest tests/mcp_server -v

Cada test habla con el servidor MCP por HTTP (como lo haría Playground o el agente) y el servidor habla
con la API de TrackFlow real. Ver tests/mcp/conftest.py.
"""

from __future__ import annotations

import logging

import httpx
import pytest

from mcps.trackflow_mcp import scopes as s
from mcps.trackflow_mcp.errors import ErrorCode
from packages.shared.incident_model import BRANCHES, CATEGORIES, ORIGINS, STATUSES
from services.api import store
from tests.mcp_server.support import ALL, ISSUER, error_of

NEW_INCIDENT = {"title": "Palé dañado en muelle 3", "description": "La carretilla golpeó un palé durante la descarga.",
                "category": "warehouse_incident", "origin": "branch", "branch": "zaragoza_warehouse"}
INITIALIZE = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
              "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}}
HEADERS = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}


# ---------------------------------------------------------------------------
# 1. OAuth: metadata del recurso y rechazo sin token válido (capa HTTP, mcpauth)
# ---------------------------------------------------------------------------

def test_protected_resource_metadata_is_public_and_points_to_logto(mcp_server):
    response = httpx.get(f"{mcp_server.base}/.well-known/oauth-protected-resource/mcp")
    assert response.status_code == 200
    metadata = response.json()
    assert metadata["resource"] == mcp_server.url
    assert metadata["authorization_servers"] == [ISSUER]
    assert set(metadata["scopes_supported"]) == set(s.ALL_SCOPES)
    assert "inventory:write" not in metadata["scopes_supported"]
    assert metadata["bearer_methods_supported"] == ["header"]


def test_without_token_nothing_is_reachable_and_401_says_where_to_get_one(mcp_server):
    for body in (INITIALIZE, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}):
        response = httpx.post(mcp_server.url, json=body, headers=HEADERS)
        assert response.status_code == 401
        challenge = response.headers["www-authenticate"]
        assert challenge.startswith("Bearer")
        assert f"{mcp_server.base}/.well-known/oauth-protected-resource/mcp" in challenge


@pytest.mark.parametrize("case", ["bad_signature", "expired", "wrong_audience", "wrong_issuer", "garbage"])
def test_invalid_tokens_get_401(mcp_server, mint_token, case):
    token = {
        "bad_signature": lambda: mint_token(key=mint_token.other_key),
        "expired": lambda: mint_token(expires_in=-3600),
        "wrong_audience": lambda: mint_token(aud="https://otra-api.trackflow.test"),
        "wrong_issuer": lambda: mint_token(iss="https://atacante.test/oidc"),
        "garbage": lambda: "esto.no.es-un-jwt",
    }[case]()
    response = httpx.post(mcp_server.url, json=INITIALIZE, headers={**HEADERS, "Authorization": f"Bearer {token}"})
    assert response.status_code == 401


def test_with_a_valid_token_the_session_initializes(mcp_session, mint_token):
    init = mcp_session(mint_token(), lambda session, init: _return(init))
    assert init.serverInfo.name == "trackflow"
    assert "INVENTORY_READ_ONLY" in init.instructions and "incidents:write" in init.instructions


async def _return(value):
    return value


# ---------------------------------------------------------------------------
# 2. Discovery: lo que un agente sin contexto humano necesita para usar el servidor
# ---------------------------------------------------------------------------

@pytest.fixture
def tools(mcp_session, mint_token):
    async def action(session, _init):
        return {tool.name: tool for tool in (await session.list_tools()).tools}
    return mcp_session(mint_token(scopes=()), action)   # listar no exige scopes: solo un token válido


def test_every_tool_is_documented_for_discovery(tools):
    assert set(tools) == set(s.TOOL_SCOPES)
    for name, tool in tools.items():
        assert tool.title and len(tool.description) > 80, name
        assert tool.inputSchema["type"] == "object"
        assert tool.annotations is not None and tool.annotations.readOnlyHint is not None
        for scope in s.TOOL_SCOPES[name]:
            assert f"Scope: {scope}" in tool.description, name   # la descripción dice qué permiso exige
        for field, schema in tool.inputSchema.get("properties", {}).items():
            assert schema.get("description"), f"{name}.{field} sin descripción"
        if name != s.MODIFY_INVENTORY:
            assert tool.outputSchema is not None, name
            assert tool.inputSchema["additionalProperties"] is False, name


def test_domain_values_in_the_schemas_are_the_api_ones(tools):
    """Los enums del discovery salen de los schemas de la API: mismos campos y mismos valores."""
    create = tools[s.CREATE_INCIDENT].inputSchema["properties"]
    assert set(create) == {"title", "description", "category", "origin", "branch"}
    assert create["category"]["enum"] == list(CATEGORIES)
    assert create["origin"]["enum"] == list(ORIGINS)
    assert create["branch"]["enum"] == list(BRANCHES)
    status = tools[s.UPDATE_INCIDENT_STATUS].inputSchema["properties"]
    assert set(status) == {"incident_id", "status"} and status["status"]["enum"] == list(STATUSES)
    assert set(tools[s.GET_INVENTORY_PRODUCT].inputSchema["properties"]) == {"sku_id"}
    product = tools[s.GET_INVENTORY_PRODUCT].outputSchema["properties"]
    assert {"id", "sku", "name", "warehouse", "current_stock", "stock_by_warehouse"} <= set(product)


def test_annotations_tell_read_only_from_writes(tools):
    for name in (s.GET_INCIDENT, s.LIST_INCIDENTS, s.GET_INVENTORY_PRODUCT, s.SEARCH_INVENTORY_PRODUCTS):
        assert tools[name].annotations.readOnlyHint is True
    assert tools[s.CREATE_INCIDENT].annotations.readOnlyHint is False
    assert tools[s.UPDATE_INCIDENT_STATUS].annotations.destructiveHint is True   # resolved/discarded son finales
    assert "NO PERMITIDO" in tools[s.MODIFY_INVENTORY].description


# ---------------------------------------------------------------------------
# 3. Incidents Manager: crear, consultar, listar y cambiar estado por el ciclo de vida
# ---------------------------------------------------------------------------

def test_full_ticket_flow_create_get_list_and_lifecycle(call, mcp_server):
    created = call(s.CREATE_INCIDENT, NEW_INCIDENT, scopes=["incidents:write"])
    assert not created.isError
    ticket = created.structuredContent
    assert ticket["status"] == "open" and ticket["id"] >= 1
    assert store.get_incident_by_id(ticket["id"])["title"] == NEW_INCIDENT["title"]   # está en el gestor real

    fetched = call(s.GET_INCIDENT, {"incident_id": ticket["id"]}, scopes=["incidents:read"]).structuredContent
    assert fetched["status"] == "open" and fetched["branch"] == "zaragoza_warehouse"

    listed = call(s.LIST_INCIDENTS, {"status": "open", "branch": "zaragoza_warehouse"}, scopes=["incidents:read"])
    assert listed.structuredContent["total"] == 1
    assert listed.structuredContent["incidents"][0]["id"] == ticket["id"]

    for new_status in ("in_progress", "resolved"):
        moved = call(s.UPDATE_INCIDENT_STATUS, {"incident_id": ticket["id"], "status": new_status},
                     scopes=["incidents:write"])
        assert moved.structuredContent["status"] == new_status
    # Los cambios de estado pasaron por el endpoint del CICLO DE VIDA, no por un PATCH genérico.
    patches = [path for method, path in mcp_server.transport.calls if method == "PATCH"]
    assert patches == [f"/api/incidents/{ticket['id']}/status"] * 2


def test_lifecycle_violations_are_invalid_transition(call):
    ticket = call(s.CREATE_INCIDENT, NEW_INCIDENT).structuredContent
    error = error_of(call(s.UPDATE_INCIDENT_STATUS, {"incident_id": ticket["id"], "status": "resolved"}))
    assert error["code"] == ErrorCode.INVALID_TRANSITION.value
    assert "in_progress" in error["message"]          # dice a qué estados SÍ se puede ir
    assert store.get_incident_by_id(ticket["id"])["status"] == "open"


def test_unknown_incident_is_not_found(call):
    assert error_of(call(s.GET_INCIDENT, {"incident_id": 999_999}))["code"] == "NOT_FOUND"
    assert error_of(call(s.UPDATE_INCIDENT_STATUS, {"incident_id": 999_999, "status": "in_progress"}))["code"] == "NOT_FOUND"


def test_invalid_values_and_unknown_arguments_are_validation_errors(call):
    bad_enum = error_of(call(s.CREATE_INCIDENT, {**NEW_INCIDENT, "branch": "zaragoza"}))
    assert bad_enum["code"] == "VALIDATION_ERROR" and bad_enum["details"][0]["field"] == "branch"
    extra = error_of(call(s.GET_INCIDENT, {"incident_id": 1, "include_secrets": True}))
    assert extra["code"] == "VALIDATION_ERROR"
    assert extra["details"] == [{"field": "include_secrets", "code": "unknown_argument",
                                 "message": "«get_incident» no acepta «include_secrets»."}]
    assert error_of(call(s.UPDATE_INCIDENT_STATUS, {"incident_id": 1}))["details"][0]["field"] == "status"


# ---------------------------------------------------------------------------
# 4. Mínimo privilegio: cada tool exige SU scope
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("tool,args,granted", [
    (s.CREATE_INCIDENT, NEW_INCIDENT, ["incidents:read", "inventory:read"]),          # leer no es escribir
    (s.UPDATE_INCIDENT_STATUS, {"incident_id": 1, "status": "in_progress"}, ["incidents:read"]),
    (s.GET_INCIDENT, {"incident_id": 1}, ["inventory:read"]),                         # inventario no ve tickets
    (s.SEARCH_INVENTORY_PRODUCTS, {"query": "zapatilla"}, ["incidents:read", "incidents:write"]),
])
def test_each_tool_requires_its_own_scope(call, mcp_server, tool, args, granted):
    error = error_of(call(tool, args, scopes=granted))
    assert error["code"] == "INSUFFICIENT_SCOPE"
    assert error["required_scopes"] == list(s.TOOL_SCOPES[tool])
    assert mcp_server.transport.calls == []          # se rechaza ANTES de llamar a la API


def test_unknown_tool_is_rejected(call):
    assert error_of(call("delete_everything", {}))["code"] == "UNKNOWN_TOOL"


# ---------------------------------------------------------------------------
# 5. Inventario: consulta sí, modificación NUNCA (rechazo explícito)
# ---------------------------------------------------------------------------

def test_inventory_search_and_detail(call, inventory):
    found = call(s.SEARCH_INVENTORY_PRODUCTS, {"query": "ZAPATILLA blanca 42"}, scopes=["inventory:read"])
    product = found.structuredContent["products"][0]
    assert found.structuredContent["matches"] == 1
    assert product["sku"] == "CLT-SNK-W-42" and product["current_stock"] == 120 and product["warehouse"] == "LA"

    detail = call(s.GET_INVENTORY_PRODUCT, {"sku_id": product["id"]}, scopes=["inventory:read"]).structuredContent
    assert detail["stock_by_warehouse"]["LA"] == 120
    assert call(s.SEARCH_INVENTORY_PRODUCTS, {"query": "camiseta", "warehouse": "LA"}).structuredContent["matches"] == 0
    assert error_of(call(s.GET_INVENTORY_PRODUCT, {"sku_id": 99_999}))["code"] == "NOT_FOUND"


@pytest.mark.parametrize("tool,args", [
    (s.MODIFY_INVENTORY, {"sku_id": 1, "changes": {"current_stock": 0}}),
    (s.MODIFY_INVENTORY, {}),
    (s.GET_INVENTORY_PRODUCT, {"sku_id": 1, "current_stock": 500}),
    (s.SEARCH_INVENTORY_PRODUCTS, {"query": "zapatilla", "quantity": 10, "operation": "set"}),
])
def test_any_inventory_write_attempt_is_explicitly_rejected(call, inventory, mcp_server, tool, args):
    """Con TODOS los scopes: el rechazo no es por falta de permiso, es porque el inventario no se edita."""
    error = error_of(call(tool, args, scopes=ALL))
    assert error["code"] == "INVENTORY_READ_ONLY"
    assert "solo lectura" in error["message"]
    assert all(method == "GET" for method, path in mcp_server.transport.calls if path.startswith("/inventory"))
    stock = call(s.GET_INVENTORY_PRODUCT, {"sku_id": inventory.ids["CLT-SNK-W-42"]}).structuredContent
    assert stock["current_stock"] == 120             # nada cambió


# ---------------------------------------------------------------------------
# 6. La API caída y la auditoría
# ---------------------------------------------------------------------------

def test_api_down_is_upstream_unavailable(call, mcp_server):
    mcp_server.transport.down = True
    error = error_of(call(s.GET_INCIDENT, {"incident_id": 1}))
    assert error["code"] == "UPSTREAM_UNAVAILABLE"


def test_every_tool_call_is_audited_with_tool_client_and_outcome(call, mint_token, caplog):
    caplog.set_level(logging.INFO, logger="mcp.trackflow.audit")
    call(s.CREATE_INCIDENT, NEW_INCIDENT, token=mint_token(ALL, client_id="playground-app"))
    call(s.CREATE_INCIDENT, NEW_INCIDENT, token=mint_token(["incidents:read"], client_id="agent-m2m"))
    call(s.MODIFY_INVENTORY, {"changes": {"stock": 1}}, token=mint_token(ALL, client_id="curious-app"))

    lines = [record.getMessage() for record in caplog.records if record.name == "mcp.trackflow.audit"]
    calls = [line for line in lines if line.startswith("mcp_tool_call")]
    assert len(calls) == 3
    assert "tool=create_incident client=playground-app" in calls[0] and "outcome=ok code=-" in calls[0]
    assert "client=agent-m2m" in calls[1] and "outcome=rejected code=INSUFFICIENT_SCOPE" in calls[1]
    assert "tool=modify_inventory client=curious-app" in calls[2] and "code=INVENTORY_READ_ONLY" in calls[2]
    assert any(line.startswith("mcp_inventory_write_rejected") and "['changes']" in line for line in lines)
