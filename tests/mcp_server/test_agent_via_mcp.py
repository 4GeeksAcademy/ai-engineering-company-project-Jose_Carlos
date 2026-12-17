"""La migración del agente (hito 27): sus tools llegan al Incidents Manager y al inventario SOLO por MCP.

Aquí no hay dobles en el camino de datos: agent_tools → agent_mcp_client → langchain-mcp-adapters →
servidor MCP (HTTP, con token) → API de TrackFlow → TinyDB / SQLite. Lo único sustituido es Logto
(el token lo firma el test; ver support.py).

    uv run python -m pytest tests/mcp_server/test_agent_via_mcp.py -v
"""

from __future__ import annotations

import logging

import httpx
import pytest

from data.pipelines import agent, agent_mcp_client, agent_tools
from data.pipelines.agent_mcp_client import ClientCredentialsAuth
from data.pipelines.agent_router import RoutePlan
from services.api import store

INCIDENT = {"title": "Paquete perdido en Zaragoza", "description": "El cliente no recibió el pedido 123.",
            "category": "lost_parcel", "origin": "customer", "branch": "zaragoza_warehouse", "status": "in_progress",
            "created_at": "2026-12-01T09:00:00+00:00", "updated_at": "2026-12-14T10:00:00+00:00"}


@pytest.fixture
def incident():
    return store.create_incident(dict(INCIDENT))


def test_get_incident_goes_through_the_mcp_server(agent_via_mcp, incident):
    result = agent_tools.get_incident({"incident_id": incident["id"]})
    assert result.status == "ok"
    assert result.output["status"] == "in_progress" and result.output["id"] == incident["id"]
    # La petición la hizo el SERVIDOR MCP (con su cuenta de servicio), no el agente directamente.
    assert ("GET", f"/api/incidents/{incident['id']}") in agent_via_mcp.transport.calls


def test_unknown_incident_is_not_found_not_an_error(agent_via_mcp):
    assert agent_tools.get_incident({"incident_id": 999_999}).status == "not_found"


def test_list_incidents_joins_one_mcp_call_per_branch(agent_via_mcp):
    for branch, status in [("zaragoza_warehouse", "open"), ("zaragoza_office", "open"), ("la_office", "open"),
                           ("zaragoza_office", "resolved")]:
        store.create_incident({**INCIDENT, "branch": branch, "status": status})
    result = agent_tools.list_incidents({"status": "open", "branches": ["zaragoza_warehouse", "zaragoza_office"]})
    assert result.status == "ok"
    assert result.output["total"] == 2 and result.output["by_status"] == {"open": 2}
    assert {item["branch"] for item in result.output["incidents"]} == {"zaragoza_warehouse", "zaragoza_office"}


def test_product_stock_through_mcp(agent_via_mcp, inventory):
    result = agent_tools.get_product_stock({"product": "zapatilla blanca 42"})
    assert result.status == "ok"
    product = result.output["products"][0]
    assert product["sku"] == "CLT-SNK-W-42" and product["current_stock"] == 120
    assert agent_tools.get_product_stock({"product": "patinete eléctrico"}).status == "not_found"


def test_incidents_manager_down_is_unavailable_and_the_graph_recovers(agent_via_mcp, incident):
    agent_via_mcp.transport.down = True
    result = agent_tools.get_incident({"incident_id": incident["id"]})
    assert result.status == "unavailable" and result.exception == "McpToolError"


def test_mcp_server_unreachable_is_unavailable(agent_via_mcp, monkeypatch):
    monkeypatch.setenv("AGENT_MCP_URL", "http://127.0.0.1:9/mcp")   # nadie escucha ahí
    agent_mcp_client.reset()
    assert agent_tools.get_incident({"incident_id": 1}, timeout=5).status == "unavailable"


def test_the_agent_token_cannot_write(agent_via_mcp):
    """Mínimo privilegio: aunque alguien añadiera una llamada de escritura, el token del agente no vale."""
    with pytest.raises(agent_mcp_client.McpToolError) as error:
        agent_mcp_client.call_tool("create_incident", {k: INCIDENT[k] for k in ("title", "description", "category",
                                                                                  "origin", "branch")})
    assert error.value.code == "INSUFFICIENT_SCOPE"
    assert store.get_all_incidents() == []


def test_the_graph_routes_to_the_mcp_tool_and_audits_the_agent(agent_via_mcp, incident, caplog):
    """El grafo de producción (tool_fns por defecto) con el enrutamiento de siempre: ahora pasa por MCP."""
    caplog.set_level(logging.INFO, logger="mcp.trackflow.audit")
    prompts = []

    def generate(question, context, *, tools=None):
        prompts.append(tools)
        return "La incidencia está en curso."

    graph = agent.build_graph(checkpointer=agent.open_checkpointer(":memory:"), retrieve_fn=lambda q: [],
                              generate_fn=generate, router_fn=lambda q: RoutePlan(incident_id=incident["id"]))
    run = agent.run(f"¿En qué estado está la incidencia {incident['id']}?", agent=graph)
    assert run.trace["sources"] == [agent.GET_INCIDENT]
    assert agent.TOOL_FALLBACK not in run.trace["nodes"]
    assert prompts[0]["results"][0]["output"]["status"] == "in_progress"
    audit = [r.getMessage() for r in caplog.records if r.getMessage().startswith("mcp_tool_call")]
    assert any("tool=get_incident client=agent-m2m" in line and "outcome=ok" in line for line in audit)


# ---------------------------------------------------------------------------
# El token del agente: client_credentials contra Logto (con un Logto simulado por MockTransport)
# ---------------------------------------------------------------------------

def test_client_credentials_asks_logto_for_a_token_for_the_mcp_resource():
    requests = []

    def logto(request: httpx.Request):
        requests.append(request)
        if request.url.path.endswith("/.well-known/openid-configuration"):
            return httpx.Response(200, json={"token_endpoint": "https://t.logto.test/oidc/token"})
        return httpx.Response(200, json={"access_token": f"tok-{len(requests)}", "expires_in": 3600})

    auth = ClientCredentialsAuth("https://t.logto.test/oidc", "agent-id", "agent-secret",
                                 "https://mcp.test/mcp", "incidents:read inventory:read",
                                 transport=httpx.MockTransport(logto))
    assert auth.token() == "tok-2"
    assert auth.token() == "tok-2"                    # en caché: no vuelve a pedirlo
    token_request = requests[1]
    form = dict(httpx.QueryParams(token_request.content.decode()))
    assert form == {"grant_type": "client_credentials", "resource": "https://mcp.test/mcp",
                    "scope": "incidents:read inventory:read"}
    assert token_request.headers["authorization"].startswith("Basic ")   # client_id:secret, nunca en el cuerpo
    assert auth.token(refresh=True) == "tok-3" and len(requests) == 3     # el discovery se hace una vez


def test_missing_agent_credentials_fail_with_a_clear_message(monkeypatch):
    for name in ("AGENT_MCP_CLIENT_ID", "AGENT_MCP_CLIENT_SECRET"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("MCP_AUTH_ISSUER", "https://t.logto.test/oidc")
    monkeypatch.setenv("MCP_RESOURCE_URL", "https://mcp.test/mcp")
    with pytest.raises(agent_mcp_client.McpClientConfigError, match="AGENT_MCP_CLIENT_ID"):
        agent_mcp_client.auth_from_env()
