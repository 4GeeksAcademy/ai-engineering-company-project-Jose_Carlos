"""El agente como CLIENTE del servidor MCP de TrackFlow (hito 27), con langchain-mcp-adapters.

Antes (hito 26) las tools del agente leían en proceso de `store` e `inventory_service`. Ahora el agente
no conoce ni TinyDB ni Supabase: pide las tools al servidor MCP (mcps/trackflow_mcp) y las invoca como
cualquier otro cliente. Un solo camino hacia el Incidents Manager y el inventario: el servidor MCP.

    agente ──(1) client_credentials──► Logto           token con aud = MCP_RESOURCE_URL y scopes de lectura
           ──(2) tools/list, tools/call + Bearer ──► servidor MCP ──► API de TrackFlow

Variables de entorno (.env):

    AGENT_MCP_URL              dónde conecta el agente (vacío = MCP_RESOURCE_URL). En Codespaces puede ser
                               http://localhost:8001/mcp aunque el recurso sea la URL pública: el token se
                               pide para el RECURSO (la audiencia), no para la dirección por la que se llega.
    MCP_RESOURCE_URL           el identificador del recurso (el mismo que usa el servidor MCP)
    MCP_AUTH_ISSUER            el issuer de Logto
    AGENT_MCP_CLIENT_ID / AGENT_MCP_CLIENT_SECRET   la aplicación máquina a máquina del agente en Logto
    AGENT_MCP_SCOPES           por defecto "incidents:read inventory:read": el agente solo LEE, así que su
                               token no puede crear ni cambiar tickets aunque alguien lo intentara.

`call_tool(name, args)` es síncrona (los nodos del grafo lo son): abre su propio bucle asyncio. La llama
agent_tools dentro de un hilo con timeout, así que nunca hay otro bucle corriendo en ese hilo.
"""

from __future__ import annotations

import asyncio
import json
import os
import threading
import time
import uuid
from typing import Any

import httpx
from langchain_core.tools import BaseTool
from langchain_mcp_adapters.client import MultiServerMCPClient

SERVER_NAME = "trackflow"
DEFAULT_SCOPES = "incidents:read inventory:read"
TOKEN_REFRESH_MARGIN_SECONDS = 60


class McpToolError(Exception):
    """La tool respondió con isError: lleva el código estable del servidor (NOT_FOUND, INSUFFICIENT_SCOPE...)."""

    def __init__(self, code: str, message: str = ""):
        super().__init__(f"{code}: {message}")
        self.code = code


class McpClientConfigError(RuntimeError):
    """Falta configuración del cliente MCP del agente."""


# ---------------------------------------------------------------------------
# 1. El token: OAuth 2.0 client_credentials contra Logto (máquina a máquina, sin usuario)
# ---------------------------------------------------------------------------

class ClientCredentialsAuth(httpx.Auth):
    """httpx.Auth que añade `Authorization: Bearer <token>` y lo renueva antes de que caduque.

    El token se pide al token_endpoint que anuncia Logto en <issuer>/.well-known/openid-configuration:

        POST token_endpoint   (Authorization: Basic base64(client_id:client_secret))
        grant_type=client_credentials & resource=<MCP_RESOURCE_URL> & scope=incidents:read inventory:read

    `resource` (RFC 8707) es lo que hace que Logto emita el token PARA el servidor MCP (aud = esa URL).
    Si el servidor responde 401 (token revocado o caducado antes de tiempo) se pide uno nuevo y se repite.
    """

    def __init__(self, issuer: str, client_id: str, client_secret: str, resource: str, scopes: str,
                 *, transport: httpx.BaseTransport | None = None):
        self._issuer = issuer.rstrip("/")
        self._client_id = client_id
        self._client_secret = client_secret
        self._resource = resource
        self._scopes = scopes
        self._transport = transport
        self._token: str | None = None
        self._expires_at = 0.0
        self._token_endpoint: str | None = None
        self._lock = threading.Lock()   # un token compartido por todas las corridas del proceso

    def _fetch(self) -> str:
        with httpx.Client(timeout=5, transport=self._transport) as client:
            if self._token_endpoint is None:
                discovery = client.get(f"{self._issuer}/.well-known/openid-configuration")
                discovery.raise_for_status()
                self._token_endpoint = discovery.json()["token_endpoint"]
            response = client.post(
                self._token_endpoint,
                data={"grant_type": "client_credentials", "resource": self._resource, "scope": self._scopes},
                auth=(self._client_id, self._client_secret),
            )
            response.raise_for_status()
        body = response.json()
        self._token = body["access_token"]
        self._expires_at = time.monotonic() + float(body.get("expires_in", 3600)) - TOKEN_REFRESH_MARGIN_SECONDS
        return self._token

    def token(self, *, refresh: bool = False) -> str:
        with self._lock:
            if refresh or self._token is None or time.monotonic() >= self._expires_at:
                return self._fetch()
            return self._token

    def auth_flow(self, request):
        request.headers["Authorization"] = f"Bearer {self.token()}"
        response = yield request
        if response.status_code == 401:
            request.headers["Authorization"] = f"Bearer {self.token(refresh=True)}"
            yield request


def auth_from_env() -> httpx.Auth:
    missing = [name for name in ("MCP_AUTH_ISSUER", "MCP_RESOURCE_URL", "AGENT_MCP_CLIENT_ID", "AGENT_MCP_CLIENT_SECRET")
               if not os.getenv(name, "").strip()]
    if missing:
        raise McpClientConfigError(f"Faltan variables del cliente MCP del agente: {', '.join(missing)}")
    return ClientCredentialsAuth(
        issuer=os.environ["MCP_AUTH_ISSUER"].strip(),
        client_id=os.environ["AGENT_MCP_CLIENT_ID"].strip(),
        client_secret=os.environ["AGENT_MCP_CLIENT_SECRET"].strip(),
        resource=os.environ["MCP_RESOURCE_URL"].strip().rstrip("/"),
        scopes=os.getenv("AGENT_MCP_SCOPES", "").strip() or DEFAULT_SCOPES,
    )


def server_url() -> str:
    url = (os.getenv("AGENT_MCP_URL", "").strip() or os.getenv("MCP_RESOURCE_URL", "").strip()).rstrip("/")
    if not url:
        raise McpClientConfigError("Falta AGENT_MCP_URL (o MCP_RESOURCE_URL): ¿dónde está el servidor MCP?")
    return url


# ---------------------------------------------------------------------------
# 2. Las tools, cargadas del servidor MCP con langchain-mcp-adapters
# ---------------------------------------------------------------------------

_tools: dict[str, BaseTool] | None = None
_tools_lock = threading.Lock()
_auth: httpx.Auth | None = None


def reset() -> None:
    """Olvida las tools y el token cargados (tests, o si cambia la configuración)."""
    global _tools, _auth
    with _tools_lock:
        _tools, _auth = None, None


def _client() -> MultiServerMCPClient:
    global _auth
    _auth = _auth or auth_from_env()
    return MultiServerMCPClient({
        SERVER_NAME: {"transport": "streamable_http", "url": server_url(), "auth": _auth, "timeout": 10},
    })


async def _load_tools() -> dict[str, BaseTool]:
    """tools/list una vez por proceso. Cada tool abre su propia sesión al invocarse (sin estado)."""
    global _tools
    if _tools is None:
        tools = await _client().get_tools()
        with _tools_lock:
            _tools = {tool.name: tool for tool in tools}
    return _tools


def _error_from(content: Any) -> McpToolError:
    """El JSON {"error": {"code", "message"}} que el servidor pone en el texto de un resultado con isError."""
    text = content if isinstance(content, str) else " ".join(
        block.get("text", "") for block in content if isinstance(block, dict))
    try:
        error = json.loads(text)["error"]
        return McpToolError(error["code"], error.get("message", ""))
    except (ValueError, KeyError, TypeError):
        return McpToolError("UNKNOWN", text[:200])


async def acall_tool(name: str, args: dict[str, Any]) -> dict[str, Any]:
    tools = await _load_tools()
    if name not in tools:
        raise McpToolError("UNKNOWN_TOOL", f"el servidor MCP no ofrece «{name}»")
    # Invocar con un ToolCall devuelve un ToolMessage: `.artifact` trae el structuredContent y
    # `.status == "error"` marca un resultado con isError (handle_tool_errors=True, el valor por defecto).
    message = await tools[name].ainvoke({"type": "tool_call", "name": name, "args": args, "id": uuid.uuid4().hex})
    if message.status == "error":
        raise _error_from(message.content)
    if message.artifact is None:
        raise McpToolError("NO_STRUCTURED_CONTENT", f"«{name}» no devolvió datos estructurados")
    return message.artifact["structured_content"]


def call_tool(name: str, args: dict[str, Any]) -> dict[str, Any]:
    """Versión síncrona para los nodos del grafo. Lanza McpToolError o el error de red/HTTP tal cual."""
    return asyncio.run(acall_tool(name, args))
