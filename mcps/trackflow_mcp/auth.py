"""OAuth con MCP Auth (mcpauth) en modo RESOURCE SERVER: este servidor no emite tokens, solo los valida.

Reparto de papeles (OAuth 2.1 + especificación de autorización de MCP):

    Logto (servidor de autorización)   autentica a usuarios y máquinas y firma los access tokens (JWT)
    Este servidor (servidor de recurso) publica qué protege y quién emite sus tokens, y valida cada token
    El cliente MCP (agente, Playground) pide el token a Logto y lo envía en `Authorization: Bearer ...`

Lo que monta este módulo:

1. Protected Resource Metadata (RFC 9728) en /.well-known/oauth-protected-resource/mcp:
   `resource` (la URL del endpoint MCP), `authorization_servers` (el issuer de Logto),
   `scopes_supported` y `bearer_methods_supported`. Un cliente que recibe un 401 sigue la URL de la
   cabecera WWW-Authenticate, lee esta metadata y sabe a quién pedir el token y con qué scopes.
2. El middleware Bearer: para cada petición a /mcp comprueba firma (con las claves públicas JWKS de
   Logto), issuer, audiencia (= MCP_RESOURCE_URL) y caducidad. Si algo falla responde 401 ANTES de
   que la petición llegue a MCP: sin token válido no se puede ni listar tools.
3. Los scopes POR TOOL no se comprueban aquí (el `required_scopes` de mcpauth se aplica a todo el
   endpoint por igual): los comprueba server.py con la tabla de scopes.py.

Por qué la información del token se copia al `scope` ASGI de la petición (ExposeAuthInfo): mcpauth la
deja en una ContextVar, y el SDK de MCP ejecuta las tools en tareas propias donde esa variable no
siempre es la de la petición actual. El `scope` sí viaja con cada mensaje (ctx.request_context.request),
así que es la forma segura de saber qué token trajo ESTA llamada.
"""

from __future__ import annotations

from mcpauth import MCPAuth
from mcpauth.config import AuthServerConfig, AuthServerType
from mcpauth.types import AuthInfo, ResourceServerConfig, ResourceServerMetadata
from mcpauth.utils import fetch_server_config
from starlette.types import ASGIApp, Receive, Scope, Send

from mcps.trackflow_mcp.config import Settings
from mcps.trackflow_mcp.scopes import ALL_SCOPES

AUTH_INFO_KEY = "mcp_auth_info"
RESOURCE_NAME = "TrackFlow MCP — Incidents Manager e inventario (solo lectura)"


def load_auth_server(settings: Settings) -> AuthServerConfig:
    """Descarga la metadata OIDC de Logto (<issuer>/.well-known/openid-configuration): endpoints y jwks_uri."""
    return fetch_server_config(settings.issuer, type=AuthServerType.OIDC)


def build_mcp_auth(settings: Settings, auth_server: AuthServerConfig | None = None) -> MCPAuth:
    """MCPAuth en modo resource server. `auth_server` se inyecta en los tests (sin red)."""
    auth_server = auth_server or load_auth_server(settings)
    return MCPAuth(
        protected_resources=ResourceServerConfig(
            metadata=ResourceServerMetadata(
                resource=settings.resource_url,
                authorization_servers=[auth_server],
                scopes_supported=list(ALL_SCOPES),
                bearer_methods_supported=["header"],
                resource_name=RESOURCE_NAME,
                resource_documentation=settings.resource_documentation,
            )
        )
    )


def bearer_middleware(mcp_auth: MCPAuth, settings: Settings):
    """La clase middleware de mcpauth que valida el JWT de cada petición a /mcp."""
    return mcp_auth.bearer_auth_middleware(
        "jwt",
        resource=settings.resource_url,
        audience=settings.resource_url,     # el token debe ser PARA este servidor (RFC 8707)
        show_error_details=settings.auth_error_details,
    )


class ExposeAuthInfo:
    """Middleware ASGI (va DENTRO del de mcpauth): copia el AuthInfo validado al scope de la petición."""

    def __init__(self, app: ASGIApp, mcp_auth: MCPAuth):
        self.app = app
        self.mcp_auth = mcp_auth

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            scope.setdefault("state", {})[AUTH_INFO_KEY] = self.mcp_auth.auth_info
        await self.app(scope, receive, send)


def auth_info_from_request(request) -> AuthInfo | None:
    """El AuthInfo de la petición HTTP que trajo el mensaje MCP (None fuera de HTTP)."""
    if request is None:
        return None
    return request.scope.get("state", {}).get(AUTH_INFO_KEY)
