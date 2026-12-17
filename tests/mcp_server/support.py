"""Fixtures del servidor MCP (hito 27): el servidor DE VERDAD, escuchando en un puerto, sin red externa.

Viven en este módulo (no en conftest.py) para que también las usen los evals del agente
(tests/pipelines): basta con importarlas. tests/mcp_server/conftest.py las importa todas.

Qué es real y qué se sustituye:

    real          el servidor MCP (uvicorn + Starlette + FastMCP + mcpauth), escuchando en 127.0.0.1
    real          la API de TrackFlow (services.api.main.app), con TinyDB de pruebas y el inventario en
                  un SQLite en memoria; el servidor MCP la llama por HTTP con una cuenta de servicio real
    sustituido    Logto. En su lugar, una clave RSA generada en el test firma los tokens y su clave
                  pública se sirve como JWKS (se parchea PyJWKClient.fetch_data). mcpauth valida esos
                  tokens exactamente igual que los de Logto: firma, issuer, audiencia, caducidad, scopes.

`mint_token(scopes)` emite un access token como el de Logto para una aplicación M2M con esos scopes.
"""

from __future__ import annotations

import asyncio
import json
import socket
import threading
import time
import uuid
from types import SimpleNamespace

import httpx
import jwt
import pytest
import uvicorn
from cryptography.hazmat.primitives.asymmetric import rsa
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcpauth.config import AuthorizationServerMetadata, AuthServerConfig, AuthServerType
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine

import services.api.main as main
import services.models  # noqa: F401 - registra las tablas en SQLModel.metadata
from data.pipelines import agent_mcp_client
from mcps.trackflow_mcp.api_client import TrackFlowApi
from mcps.trackflow_mcp.config import Settings
from mcps.trackflow_mcp.server import create_app
from services import inventory_service
from services.api import store, user_service
from services.database import get_db
from services.schemas import SKUCreate, StockEntryCreate

ISSUER = "https://tenant.logto.test/oidc"
ALL = ("incidents:read", "incidents:write", "inventory:read")
AGENT_SCOPES = ("incidents:read", "inventory:read")   # los del cliente M2M del agente en Logto
KID = "test-key"
SERVICE_PASSWORD = "mcp-service-password"

_PRIVATE_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
_OTHER_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)   # firma «falsa»


def _jwks() -> dict:
    public = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(_PRIVATE_KEY.public_key()))
    return {"keys": [{**public, "kid": KID, "use": "sig", "alg": "RS256"}]}


def auth_server_config() -> AuthServerConfig:
    """La metadata OIDC que Logto publicaría en <issuer>/.well-known/openid-configuration."""
    return AuthServerConfig(type=AuthServerType.OIDC, metadata=AuthorizationServerMetadata(
        issuer=ISSUER,
        authorization_endpoint=f"{ISSUER}/auth",
        token_endpoint=f"{ISSUER}/token",
        jwks_uri=f"{ISSUER}/jwks",
        response_types_supported=["code"],
    ))


@pytest.fixture(autouse=True)
def logto_jwks(monkeypatch):
    """PyJWKClient (lo usa mcpauth) recibe nuestro JWKS en vez de descargar el de Logto."""
    monkeypatch.setattr(jwt.PyJWKClient, "fetch_data", lambda self: _jwks())


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class RecordingTransport(httpx.ASGITransport):
    """La API real por ASGI, apuntando qué peticiones le llegan. `down=True` simula la API caída."""

    def __init__(self, app):
        super().__init__(app=app)
        self.calls: list[tuple[str, str]] = []
        self.down = False

    async def handle_async_request(self, request):
        if self.down:
            raise httpx.ConnectError("API caída (simulada)", request=request)
        self.calls.append((request.method, request.url.path))
        return await super().handle_async_request(request)


@pytest.fixture(scope="module")
def mcp_server():
    """El servidor MCP escuchando en un puerto libre, con la API de TrackFlow detrás."""
    email = f"mcp-service-{uuid.uuid4().hex[:8]}@trackflow.com"
    user_service.create_user(email, SERVICE_PASSWORD)
    port = _free_port()
    settings = Settings(issuer=ISSUER, resource_url=f"http://127.0.0.1:{port}/mcp", service_email=email,
                        service_password=SERVICE_PASSWORD, api_url="http://api.test", port=port)
    transport = RecordingTransport(main.app)
    api = TrackFlowApi(settings.api_url, email, SERVICE_PASSWORD, transport=transport)
    app = create_app(settings, api=api, auth_server=auth_server_config())
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started:
        assert time.monotonic() < deadline, "el servidor MCP no arrancó"
        time.sleep(0.02)
    yield SimpleNamespace(url=settings.resource_url, base=f"http://127.0.0.1:{port}", settings=settings,
                          transport=transport)
    server.should_exit = True
    thread.join(timeout=5)


@pytest.fixture(autouse=True)
def api_state(mcp_server):
    """Cada test: sin incidencias, la API «viva» y sin peticiones apuntadas."""
    store.clear_incidents()
    mcp_server.transport.calls.clear()
    mcp_server.transport.down = False
    yield
    store.clear_incidents()


@pytest.fixture
def inventory():
    """El inventario real (la API sobre un SQLite en memoria) con dos productos con stock."""
    engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
    SQLModel.metadata.create_all(engine)
    user, _ = user_service.create_user(f"almacen-{uuid.uuid4().hex[:8]}@trackflow.com", "s3cret-password")
    products = {}
    with Session(engine) as db:
        for name, code, warehouse, units in [("Zapatilla blanca clásica - Talla 42", "CLT-SNK-W-42", "LA", 120),
                                             ("Camiseta algodón azul - Talla M", "CLT-TSH-B-M", "ZGZ", 0)]:
            sku = inventory_service.create_sku(db, SKUCreate(name=name, sku=code, client_name="PureStep Footwear",
                                                             category="fashion", warehouse=warehouse))
            if units:
                inventory_service.register_entry(db, StockEntryCreate(sku_id=sku.id, quantity=units,
                                                                      reference="PO-1", warehouse=warehouse),
                                                 user["id"])
            products[code] = sku.id

    def test_db():
        with Session(engine) as session:
            yield session

    main.app.dependency_overrides[get_db] = test_db
    yield SimpleNamespace(engine=engine, ids=products)
    main.app.dependency_overrides.pop(get_db, None)
    engine.dispose()


@pytest.fixture
def mint_token(mcp_server):
    """Un access token como el de Logto: RS256, iss, aud = la URL del servidor MCP, scope, client_id."""

    def _mint(scopes=ALL, *, aud=None, iss=ISSUER, expires_in=600, key=_PRIVATE_KEY, client_id="m2m-test-client"):
        now = int(time.time())
        claims = {"iss": iss, "sub": client_id, "client_id": client_id, "aud": aud or mcp_server.url,
                  "scope": " ".join(scopes), "iat": now, "exp": now + expires_in, "jti": uuid.uuid4().hex}
        return jwt.encode(claims, key, algorithm="RS256", headers={"kid": KID})

    _mint.other_key = _OTHER_KEY
    return _mint


@pytest.fixture
def mcp_session(mcp_server):
    """mcp_session(token, action): abre una sesión MCP con ese Bearer, llama a initialize y ejecuta action."""

    def _run(token, action):
        async def go():
            async with httpx.AsyncClient(headers={"Authorization": f"Bearer {token}"}, timeout=10) as http:
                async with streamable_http_client(mcp_server.url, http_client=http) as (read, write, _):
                    async with ClientSession(read, write) as session:
                        init = await session.initialize()
                        return await action(session, init)
        return asyncio.run(go())

    return _run


@pytest.fixture
def call(mcp_session, mint_token):
    """call(tool, args, scopes=ALL) → CallToolResult. El atajo de la mayoría de tests."""

    def _call(tool, args=None, scopes=ALL, token=None):
        async def action(session, _init):
            return await session.call_tool(tool, args or {})
        return mcp_session(token or mint_token(scopes), action)

    return _call



@pytest.fixture
def agent_via_mcp(mcp_server, mint_token, monkeypatch):
    """El cliente MCP del agente apuntando a este servidor, con un token como el de su app M2M de Logto."""

    class Bearer(httpx.Auth):
        def __init__(self, token):
            self.token = token

        def auth_flow(self, request):
            request.headers["Authorization"] = f"Bearer {self.token}"
            yield request

    monkeypatch.setenv("AGENT_MCP_URL", mcp_server.url)
    monkeypatch.setattr(agent_mcp_client, "auth_from_env", lambda: Bearer(mint_token(AGENT_SCOPES, client_id="agent-m2m")))
    agent_mcp_client.reset()
    yield mcp_server
    agent_mcp_client.reset()


def error_of(result) -> dict:
    """El {"code", "message", ...} de un resultado con isError."""
    assert result.isError, result
    return result.structuredContent["error"]
