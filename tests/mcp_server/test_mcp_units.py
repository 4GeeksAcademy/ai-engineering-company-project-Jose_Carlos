"""Piezas sueltas del servidor MCP: cliente de la API, configuración y tabla de scopes (sin servidor)."""

from __future__ import annotations

import ast
import asyncio
import inspect

import httpx
import pytest

from mcps.trackflow_mcp import api_client, scopes, tools
from mcps.trackflow_mcp.api_client import TrackFlowApi
from mcps.trackflow_mcp.config import ConfigError, Settings
from mcps.trackflow_mcp.errors import ERROR_CATALOG, ErrorCode, ToolFailure
from services import direct_stock_edit

ENV = {"MCP_AUTH_ISSUER": "https://abc.logto.app/oidc/", "MCP_RESOURCE_URL": "https://x-8001.app.github.dev/mcp/",
       "MCP_SERVICE_ACCOUNT_EMAIL": "mcp@trackflow.com", "MCP_SERVICE_ACCOUNT_PASSWORD": "secret"}


# ---------------------------------------------------------------------------
# Solo lectura, capa 3: el cliente de la API solo usa GET contra /inventory
# ---------------------------------------------------------------------------

def _path_literal(node: ast.AST) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr) and node.values and isinstance(node.values[0], ast.Constant):
        return node.values[0].value
    return None


def test_api_client_only_reads_the_inventory():
    """Recorre api_client.py: toda llamada con una ruta /inventory... es `self._get(...)`."""
    tree = ast.parse(inspect.getsource(api_client))
    inventory_calls = [
        node for node in ast.walk(tree) if isinstance(node, ast.Call)
        and any((_path_literal(arg) or "").startswith("/inventory") for arg in node.args)
    ]
    assert inventory_calls, "no se encontró ninguna llamada al inventario"
    for node in inventory_calls:
        assert isinstance(node.func, ast.Attribute) and node.func.attr == "_get", ast.unparse(node)


def test_inventory_write_fields_cover_the_stock_fields_the_api_rejects():
    assert set(direct_stock_edit.PRODUCT_STOCK_FIELDS) <= set(tools.INVENTORY_WRITE_FIELDS)


# ---------------------------------------------------------------------------
# Traducción de las respuestas de la API a códigos de error
# ---------------------------------------------------------------------------

def _api(handler) -> TrackFlowApi:
    return TrackFlowApi("http://api.test", "mcp@trackflow.com", "secret", transport=httpx.MockTransport(handler))


def _login_ok(request):
    return httpx.Response(200, json={"access_token": "api-jwt", "token_type": "bearer", "expires_in": 1800})


def _code(coroutine) -> ErrorCode:
    with pytest.raises(ToolFailure) as failure:
        asyncio.run(coroutine)
    return failure.value.code


def test_service_account_logs_in_once_and_reuses_its_token():
    seen = []

    def handler(request):
        seen.append((request.method, request.url.path, request.headers.get("authorization")))
        return _login_ok(request) if request.url.path == "/auth/login" else httpx.Response(200, json={"id": 1})

    api = _api(handler)

    async def two_calls():
        await api.get_incident(1)
        await api.get_incident(2)

    asyncio.run(two_calls())
    assert [call[1] for call in seen] == ["/auth/login", "/api/incidents/1", "/api/incidents/2"]
    assert seen[1][2] == "Bearer api-jwt"


def test_expired_api_token_is_renewed_once():
    tokens = iter(["old", "new"])
    seen = []

    def handler(request):
        if request.url.path == "/auth/login":
            return httpx.Response(200, json={"access_token": next(tokens), "expires_in": 1800})
        seen.append(request.headers["authorization"])
        return httpx.Response(401) if request.headers["authorization"] == "Bearer old" else httpx.Response(200, json={"id": 1})

    assert asyncio.run(_api(handler).get_incident(1)) == {"id": 1}
    assert seen == ["Bearer old", "Bearer new"]


def test_wrong_service_account_is_upstream_auth_failed():
    assert _code(_api(lambda request: httpx.Response(401)).get_incident(1)) == ErrorCode.UPSTREAM_AUTH_FAILED


def test_network_errors_and_5xx_are_upstream_unavailable():
    def down(request):
        raise httpx.ConnectTimeout("sin red", request=request)

    assert _code(_api(down).get_incident(1)) == ErrorCode.UPSTREAM_UNAVAILABLE

    def five_hundred(request):
        return _login_ok(request) if request.url.path == "/auth/login" else httpx.Response(503, json={"detail": "x"})

    assert _code(_api(five_hundred).list_products()) == ErrorCode.UPSTREAM_UNAVAILABLE


def test_incident_validation_errors_keep_the_api_details():
    errors = [{"field": "branch", "code": "invalid_value", "message": "El valor 'x' no está permitido en 'branch'."}]

    def handler(request):
        if request.url.path == "/auth/login":
            return _login_ok(request)
        return httpx.Response(400, json={"detail": "La petición contiene campos no válidos.", "errors": errors})

    with pytest.raises(ToolFailure) as failure:
        asyncio.run(_api(handler).create_incident({"branch": "x"}))
    assert failure.value.code == ErrorCode.VALIDATION_ERROR and failure.value.details == errors


# ---------------------------------------------------------------------------
# Configuración, scopes y catálogo de errores
# ---------------------------------------------------------------------------

def test_settings_from_env_normalizes_urls():
    settings = Settings.from_env(ENV)
    assert settings.issuer == "https://abc.logto.app/oidc"
    assert settings.resource_url == "https://x-8001.app.github.dev/mcp"
    assert settings.mcp_path == "/mcp" and settings.port == 8001
    assert "secret" not in repr(settings)


def test_settings_fail_with_a_clear_message():
    with pytest.raises(ConfigError, match="MCP_AUTH_ISSUER"):
        Settings.from_env({**ENV, "MCP_AUTH_ISSUER": ""})
    with pytest.raises(ConfigError, match="con ruta"):
        Settings.from_env({**ENV, "MCP_RESOURCE_URL": "https://x-8001.app.github.dev"})


def test_scope_table_denies_by_default_and_has_no_inventory_write():
    assert scopes.missing_scopes("tool_sin_declarar", scopes.ALL_SCOPES) is None
    assert scopes.missing_scopes(scopes.CREATE_INCIDENT, ["incidents:read"]) == ["incidents:write"]
    assert scopes.missing_scopes(scopes.GET_INCIDENT, ["incidents:read"]) == []
    assert not any("inventory:write" in required for required in scopes.TOOL_SCOPES.values())


def test_every_error_code_is_documented():
    assert set(ERROR_CATALOG) == set(ErrorCode)
    for code in ErrorCode:
        assert code.value in tools.INSTRUCTIONS
