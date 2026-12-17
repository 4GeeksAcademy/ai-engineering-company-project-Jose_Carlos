"""Configuración del servidor MCP, leída de variables de entorno (.env en local).

Obligatorias (sin ellas el servidor no arranca, y lo dice):

    MCP_AUTH_ISSUER     el issuer OIDC de Logto, p. ej. https://abc123.logto.app/oidc
    MCP_RESOURCE_URL    la URL PÚBLICA del endpoint MCP, p. ej. https://<codespace>-8001.app.github.dev/mcp
                        Es el identificador del recurso (RFC 8707/9728): tiene que ser EXACTAMENTE el
                        "API identifier" del API resource creado en Logto, porque el token llega con
                        aud = ese valor y el servidor rechaza cualquier otra audiencia.
    MCP_SERVICE_ACCOUNT_EMAIL / MCP_SERVICE_ACCOUNT_PASSWORD
                        la cuenta del backoffice con la que el servidor MCP llama a la API de TrackFlow.
                        NO es el token del cliente MCP: ese nunca se reenvía (la especificación de MCP
                        prohíbe el "token passthrough").

Opcionales:

    TRACKFLOW_API_URL   la API de TrackFlow (por defecto http://localhost:8000)
    MCP_HOST / MCP_PORT dónde escucha (por defecto 127.0.0.1:8001)
    MCP_API_TIMEOUT_SECONDS   cuánto espera cada llamada a la API (por defecto 5)
    MCP_CORS_ORIGINS    orígenes de navegador permitidos, separados por comas (por defecto *)
    MCP_ALLOWED_HOSTS   cabeceras Host aceptadas (protección DNS rebinding). Vacío = sin comprobar.
    MCP_ALLOWED_ORIGINS cabeceras Origin aceptadas (protección DNS rebinding). Vacío = sin comprobar.
    MCP_AUTH_ERROR_DETAILS  true = el 401 explica el motivo exacto (solo para depurar)
    MCP_RESOURCE_DOCUMENTATION  URL de la documentación para humanos (va en la metadata del recurso)
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from urllib.parse import urlparse

DEFAULT_API_URL = "http://localhost:8000"
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8001
DEFAULT_API_TIMEOUT_SECONDS = 5.0

REQUIRED = ("MCP_AUTH_ISSUER", "MCP_RESOURCE_URL", "MCP_SERVICE_ACCOUNT_EMAIL", "MCP_SERVICE_ACCOUNT_PASSWORD")


class ConfigError(RuntimeError):
    """Falta o está mal una variable de entorno: el mensaje dice cuál y cómo arreglarlo."""


def _list(raw: str | None) -> list[str]:
    return [item.strip() for item in (raw or "").split(",") if item.strip()]


@dataclass(frozen=True)
class Settings:
    issuer: str
    resource_url: str
    service_email: str
    service_password: str = field(repr=False)   # nunca en un log ni en un repr
    api_url: str = DEFAULT_API_URL
    host: str = DEFAULT_HOST
    port: int = DEFAULT_PORT
    api_timeout_seconds: float = DEFAULT_API_TIMEOUT_SECONDS
    cors_origins: tuple[str, ...] = ("*",)
    allowed_hosts: tuple[str, ...] = ()
    allowed_origins: tuple[str, ...] = ()
    auth_error_details: bool = False
    resource_documentation: str | None = None

    @property
    def mcp_path(self) -> str:
        """La ruta del endpoint MCP, sacada de la URL pública (normalmente /mcp)."""
        return urlparse(self.resource_url).path or "/"

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> "Settings":
        env = dict(os.environ if env is None else env)
        missing = [name for name in REQUIRED if not env.get(name, "").strip()]
        if missing:
            raise ConfigError(
                f"Faltan variables de entorno del servidor MCP: {', '.join(missing)}. "
                "Cópialas de .env.example y rellénalas (ver hito_27.md, «Configurar Logto»)."
            )
        resource_url = env["MCP_RESOURCE_URL"].strip().rstrip("/")
        parsed = urlparse(resource_url)
        if parsed.scheme not in ("http", "https") or not parsed.netloc or parsed.path in ("", "/"):
            raise ConfigError(
                "MCP_RESOURCE_URL debe ser la URL completa del endpoint MCP, con ruta: "
                "p. ej. https://<codespace>-8001.app.github.dev/mcp"
            )
        return cls(
            issuer=env["MCP_AUTH_ISSUER"].strip().rstrip("/"),
            resource_url=resource_url,
            service_email=env["MCP_SERVICE_ACCOUNT_EMAIL"].strip(),
            service_password=env["MCP_SERVICE_ACCOUNT_PASSWORD"],
            api_url=(env.get("TRACKFLOW_API_URL") or DEFAULT_API_URL).strip().rstrip("/"),
            host=(env.get("MCP_HOST") or DEFAULT_HOST).strip(),
            port=int(env.get("MCP_PORT") or DEFAULT_PORT),
            api_timeout_seconds=float(env.get("MCP_API_TIMEOUT_SECONDS") or DEFAULT_API_TIMEOUT_SECONDS),
            cors_origins=tuple(_list(env.get("MCP_CORS_ORIGINS")) or ["*"]),
            allowed_hosts=tuple(_list(env.get("MCP_ALLOWED_HOSTS"))),
            allowed_origins=tuple(_list(env.get("MCP_ALLOWED_ORIGINS"))),
            auth_error_details=(env.get("MCP_AUTH_ERROR_DETAILS", "").strip().lower() == "true"),
            resource_documentation=(env.get("MCP_RESOURCE_DOCUMENTATION") or "").strip() or None,
        )
