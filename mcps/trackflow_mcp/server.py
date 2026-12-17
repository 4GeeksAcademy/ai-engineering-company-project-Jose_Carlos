"""El servidor MCP de TrackFlow: Streamable HTTP + MCP Auth + las tools del Incidents Manager e inventario.

    uv run python -m mcps.trackflow_mcp

Rutas:

    GET  /.well-known/oauth-protected-resource/mcp   Protected Resource Metadata (pública, RFC 9728)
    POST /mcp                                        el endpoint MCP (Streamable HTTP). Exige Bearer JWT.
    GET  /health                                     comprobación de vida (pública; no revela nada)

Transporte: Streamable HTTP, en modo SIN ESTADO (stateless_http) y con respuestas JSON (json_response):
- Muchos clientes remotos (el agente, Playground, otros equipos) → HTTP; stdio solo sirve para un
  cliente local que arranca el servidor como subproceso, y en stdio no hay OAuth.
- Sin estado: cada petición POST es independiente y trae su propio token. No hay sesiones que guardar
  ni que repartir entre réplicas, y el token se valida en CADA llamada (no solo al conectar).

Lo que pasa en cada `tools/call` (TrackFlowMCP.call_tool), en este orden:

    1. ¿existe la tool?                         no → UNKNOWN_TOOL
    2. ¿el token trae su scope? (scopes.py)     no → INSUFFICIENT_SCOPE (con required_scopes)
    3. ¿argumentos no declarados?               en inventario y de escritura → INVENTORY_READ_ONLY
                                                en otro caso → VALIDATION_ERROR (unknown_argument)
    4. ¿tipos y valores válidos?                no → VALIDATION_ERROR (field, code, message)
    5. ejecutar la tool → la API de TrackFlow   errores de la API → NOT_FOUND, INVALID_TRANSITION...
    6. log de auditoría: tool, cliente, resultado, código y duración (siempre, vaya bien o mal)
"""

from __future__ import annotations

import argparse
import contextlib
import json
import logging
import sys
import time
from typing import Any

import uvicorn
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.server.fastmcp.server import StreamableHTTPASGIApp
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import CallToolResult
from mcpauth.config import AuthServerConfig
from mcpauth.types import AuthInfo
from pydantic import ValidationError
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.cors import CORSMiddleware
from starlette.responses import JSONResponse
from starlette.routing import Route

from mcps.trackflow_mcp import scopes as s
from mcps.trackflow_mcp.api_client import TrackFlowApi
from mcps.trackflow_mcp.auth import ExposeAuthInfo, auth_info_from_request, bearer_middleware, build_mcp_auth
from mcps.trackflow_mcp.config import ConfigError, Settings
from mcps.trackflow_mcp.errors import ErrorCode, ToolFailure
from mcps.trackflow_mcp.tools import INSTRUCTIONS, INVENTORY_WRITE_FIELDS, READ_ONLY_MESSAGE, register_tools

SERVER_NAME = "trackflow"

audit = logging.getLogger("mcp.trackflow.audit")
logger = logging.getLogger("mcp.trackflow")


class TrackFlowMCP(FastMCP):
    """FastMCP con UN punto de control para todas las tools: scopes, argumentos, errores y auditoría."""

    def _request_auth(self) -> AuthInfo | None:
        try:
            request = self.get_context().request_context.request
        except (ValueError, LookupError):
            return None
        return auth_info_from_request(request)

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
        started = time.perf_counter()
        auth = self._request_auth()
        try:
            self._authorize(name, auth)
            if name != s.MODIFY_INVENTORY:   # esa tool acepta cualquier cosa: siempre rechaza
                self._check_arguments(name, arguments or {})
            result = await super().call_tool(name, arguments)
        except ToolFailure as failure:
            return self._failed(name, auth, failure, started, arguments)
        except ToolError as error:
            # FastMCP envuelve las excepciones de la tool en un ToolError; la nuestra va en __cause__.
            if isinstance(error.__cause__, ToolFailure):
                return self._failed(name, auth, error.__cause__, started, arguments)
            logger.exception("mcp_tool_internal_error tool=%s", name)
            return self._failed(name, auth, ToolFailure(ErrorCode.INTERNAL_ERROR, "Error inesperado del servidor MCP."),
                                started, arguments)
        self._audit(name, auth, "ok", None, started)
        return result

    # -- 1 y 2: la tool existe y el token trae sus scopes ------------------------------------------

    def _authorize(self, name: str, auth: AuthInfo | None) -> None:
        if self._tool_manager.get_tool(name) is None:
            raise ToolFailure(ErrorCode.UNKNOWN_TOOL, f"No existe la tool «{name}». Llama a tools/list.")
        granted = auth.scopes if auth else []
        missing = s.missing_scopes(name, granted)
        if missing is None:   # tool registrada pero sin scope declarado: denegar por defecto
            raise ToolFailure(ErrorCode.INSUFFICIENT_SCOPE, f"La tool «{name}» no tiene permisos definidos.",
                              required_scopes=[])
        if missing:
            raise ToolFailure(ErrorCode.INSUFFICIENT_SCOPE,
                              f"El token no tiene el scope {', '.join(missing)} que exige «{name}».",
                              required_scopes=list(s.TOOL_SCOPES[name]))

    # -- 3 y 4: argumentos declarados, con tipo y valor válidos ---------------------------------------

    def _check_arguments(self, name: str, arguments: dict[str, Any]) -> None:
        tool = self._tool_manager.get_tool(name)
        declared = set(tool.parameters.get("properties", {}))
        unknown = sorted(set(arguments) - declared)
        if unknown:
            writes = [field for field in unknown if field in INVENTORY_WRITE_FIELDS]
            if name in s.INVENTORY_TOOLS and writes:
                raise ToolFailure(ErrorCode.INVENTORY_READ_ONLY, READ_ONLY_MESSAGE,
                                  details=[{"field": field, "code": "read_only",
                                            "message": "Campo de escritura: el inventario no se modifica por MCP."}
                                           for field in writes])
            raise ToolFailure(ErrorCode.VALIDATION_ERROR, "Argumentos no declarados en el inputSchema.",
                              details=[{"field": field, "code": "unknown_argument",
                                        "message": f"«{name}» no acepta «{field}»."} for field in unknown])
        try:
            tool.fn_metadata.arg_model.model_validate(tool.fn_metadata.pre_parse_json(arguments))
        except ValidationError as error:
            raise ToolFailure(ErrorCode.VALIDATION_ERROR, "Algún argumento no es válido.", details=[
                {"field": ".".join(str(part) for part in item["loc"]) or "arguments",
                 "code": item["type"], "message": item["msg"]}
                for item in error.errors()
            ])

    # -- 6: auditoría --------------------------------------------------------------------------------

    def _failed(self, name: str, auth: AuthInfo | None, failure: ToolFailure, started: float,
                arguments: dict[str, Any] | None) -> CallToolResult:
        outcome = "rejected" if failure.code in (ErrorCode.INSUFFICIENT_SCOPE, ErrorCode.INVENTORY_READ_ONLY,
                                                 ErrorCode.UNKNOWN_TOOL) else "error"
        if failure.code == ErrorCode.INVENTORY_READ_ONLY:
            # Solo los NOMBRES de los argumentos: los valores pueden ser cualquier cosa.
            audit.warning("mcp_inventory_write_rejected tool=%s client=%s arguments=%s", name,
                          _client(auth), sorted(arguments or {}))
        self._audit(name, auth, outcome, failure.code.value, started)
        return failure.to_result()

    @staticmethod
    def _audit(name: str, auth: AuthInfo | None, outcome: str, code: str | None, started: float) -> None:
        audit.info("mcp_tool_call tool=%s client=%s subject=%s scopes=%s outcome=%s code=%s duration_ms=%.1f",
                   name, _client(auth), auth.subject if auth else None,
                   " ".join(sorted(auth.scopes)) if auth else "", outcome, code or "-",
                   (time.perf_counter() - started) * 1000)


def _client(auth: AuthInfo | None) -> str | None:
    """Quién llama: el client_id de la aplicación en Logto (o el `sub` si el token no lo trae)."""
    return (auth.client_id or auth.subject) if auth else None


def build_server(settings: Settings, api: TrackFlowApi | None = None) -> TrackFlowMCP:
    """El servidor MCP con sus tools registradas (sin la capa HTTP)."""
    if settings.allowed_hosts:
        security = TransportSecuritySettings(enable_dns_rebinding_protection=True,
                                             allowed_hosts=list(settings.allowed_hosts),
                                             allowed_origins=list(settings.allowed_origins))
    else:
        # Servidor remoto con Bearer obligatorio: sin token no hay nada que robar por DNS rebinding. Si
        # quieres además fijar Host/Origin (recomendable en producción), define MCP_ALLOWED_HOSTS/_ORIGINS.
        security = TransportSecuritySettings(enable_dns_rebinding_protection=False)
    mcp = TrackFlowMCP(
        name=SERVER_NAME,
        instructions=INSTRUCTIONS,
        stateless_http=True,
        json_response=True,
        streamable_http_path=settings.mcp_path,
        transport_security=security,
        host=settings.host,
        port=settings.port,
    )
    api = api or TrackFlowApi(settings.api_url, settings.service_email, settings.service_password,
                              timeout=settings.api_timeout_seconds)
    register_tools(mcp, api)
    # El discovery dice la verdad: los argumentos no declarados se rechazan (salvo en modify_inventory,
    # que acepta cualquier intento para poder rechazarlo con INVENTORY_READ_ONLY).
    for tool in mcp._tool_manager.list_tools():
        if tool.name != s.MODIFY_INVENTORY:
            tool.parameters["additionalProperties"] = False
    return mcp


def create_app(settings: Settings, *, api: TrackFlowApi | None = None,
               auth_server: AuthServerConfig | None = None) -> Starlette:
    """La app ASGI completa: metadata del recurso + /mcp protegido con MCP Auth + /health."""
    mcp = build_server(settings, api)
    mcp.streamable_http_app()          # crea el session manager de Streamable HTTP
    mcp_auth = build_mcp_auth(settings, auth_server)
    Bearer = bearer_middleware(mcp_auth, settings)

    # La cadena de /mcp: Bearer (mcpauth: 401 si el token no vale) → ExposeAuthInfo → Streamable HTTP.
    mcp_endpoint = Bearer(app=ExposeAuthInfo(StreamableHTTPASGIApp(mcp.session_manager), mcp_auth))

    async def health(request):
        return JSONResponse({"status": "ok", "server": SERVER_NAME})

    @contextlib.asynccontextmanager
    async def lifespan(app):
        async with mcp.session_manager.run():
            logger.info("mcp_server_started resource=%s issuer=%s api=%s", settings.resource_url,
                        settings.issuer, settings.api_url)
            yield

    app = Starlette(
        routes=[
            *mcp_auth.resource_metadata_router().routes,
            Route(settings.mcp_path, endpoint=mcp_endpoint),
            Route("/health", health),
        ],
        middleware=[
            # CORS para clientes que corren en el navegador (Playground). Solo cabeceras: el token va en
            # Authorization, nunca en cookies, así que permitir orígenes no expone credenciales ambientales.
            Middleware(CORSMiddleware, allow_origins=list(settings.cors_origins),
                       allow_methods=["GET", "POST", "DELETE", "OPTIONS"],
                       allow_headers=["Authorization", "Content-Type", "Accept", "Mcp-Session-Id",
                                      "Mcp-Protocol-Version", "Last-Event-ID"],
                       expose_headers=["Mcp-Session-Id", "WWW-Authenticate"]),
        ],
        lifespan=lifespan,
    )
    app.state.mcp = mcp
    return app


def main(argv: list[str] | None = None) -> None:
    from dotenv import load_dotenv

    parser = argparse.ArgumentParser(description="Servidor MCP de TrackFlow (Streamable HTTP + OAuth con MCP Auth).")
    parser.add_argument("--list-tools", action="store_true",
                        help="imprime el discovery (tools con sus schemas) y sale, sin arrancar ni pedir token")
    args = parser.parse_args(argv)
    for stream in (sys.stdout, sys.stderr):   # la consola de Windows no es UTF-8 por defecto
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")

    load_dotenv(override=False)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    try:
        settings = Settings.from_env()
    except ConfigError as error:
        sys.exit(f"[mcp] {error}")

    if args.list_tools:
        import asyncio

        tools = asyncio.run(build_server(settings).list_tools())
        print(json.dumps([tool.model_dump(mode="json", exclude_none=True) for tool in tools], indent=2, ensure_ascii=False))
        return

    try:
        app = create_app(settings)   # descarga la metadata OIDC de Logto: sin ella no se pueden validar tokens
    except Exception as error:  # noqa: BLE001 - red, issuer mal escrito, Logto caído...
        sys.exit(f"[mcp] No se pudo leer la metadata OIDC de {settings.issuer}/.well-known/openid-configuration "
                 f"({type(error).__name__}). Revisa MCP_AUTH_ISSUER (Logto > Application details > Issuer endpoint).")
    uvicorn.run(app, host=settings.host, port=settings.port, log_level="info")


if __name__ == "__main__":
    main()
