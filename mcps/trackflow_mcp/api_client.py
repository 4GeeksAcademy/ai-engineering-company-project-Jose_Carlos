"""Cliente HTTP de la API de TrackFlow: el ÚNICO camino del servidor MCP hacia los servicios.

Por qué HTTP y no importar `store` / `inventory_service` (como hacían las tools del hito 26):
- El servidor MCP es un proceso independiente: se despliega, escala y reinicia sin la API.
- Los cambios de estado pasan por el endpoint del ciclo de vida, PATCH /api/incidents/{id}/status,
  que valida la transición (packages/shared/incident_model.py), actualiza `updated_at` e invalida la
  caché de duplicados. Saltárselo sería duplicar (y desincronizar) esa lógica.
- La API sigue siendo la única que conoce TinyDB y Supabase.

Credenciales: una CUENTA DE SERVICIO del backoffice (MCP_SERVICE_ACCOUNT_EMAIL / _PASSWORD), que inicia
sesión en POST /auth/login y guarda su JWT hasta poco antes de que caduque. El token OAuth del cliente
MCP NUNCA se reenvía a la API: ese token se emitió para el servidor MCP (aud = su URL) y la API ni lo
entendería ni debería aceptarlo (la especificación de MCP lo llama "token passthrough" y lo prohíbe).

Inventario: SOLO GET. Todas las rutas /inventory pasan por `_get`; un test recorre este archivo y falla
si alguna llamada a /inventory usa otro método. Es la tercera capa del «solo lectura» (ver hito_27.md).

Cada fallo de la API se traduce a un ToolFailure con un código estable (errors.py).
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

import httpx

from mcps.trackflow_mcp.errors import ErrorCode, ToolFailure

logger = logging.getLogger("mcp.trackflow.api")

TOKEN_REFRESH_MARGIN_SECONDS = 60   # renovar el JWT de la API un minuto antes de que caduque


class TrackFlowApi:
    def __init__(self, base_url: str, email: str, password: str, *, timeout: float = 5.0,
                 transport: httpx.AsyncBaseTransport | None = None):
        self._base_url = base_url.rstrip("/")
        self._email = email
        self._password = password
        self._timeout = timeout
        self._transport = transport          # los tests inyectan la app FastAPI (ASGITransport)
        self._token: str | None = None
        self._token_expires_at = 0.0
        self._lock = asyncio.Lock()

    # ------------------------------------------------------------------
    # Transporte y sesión de la cuenta de servicio
    # ------------------------------------------------------------------

    def _client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(base_url=self._base_url, timeout=self._timeout, transport=self._transport)

    async def _login(self) -> str:
        try:
            async with self._client() as client:
                response = await client.post("/auth/login", json={"email": self._email, "password": self._password})
        except httpx.HTTPError as error:
            raise self._unavailable(error)
        if response.status_code != 200:
            logger.error("mcp_service_account_login_failed status=%s", response.status_code)
            raise ToolFailure(ErrorCode.UPSTREAM_AUTH_FAILED,
                              "El servidor MCP no pudo iniciar sesión en la API de TrackFlow.")
        body = response.json()
        self._token = body["access_token"]
        self._token_expires_at = time.monotonic() + float(body.get("expires_in", 1800)) - TOKEN_REFRESH_MARGIN_SECONDS
        return self._token

    async def _access_token(self, *, refresh: bool = False) -> str:
        async with self._lock:   # dos tools a la vez no hacen dos logins
            if refresh or self._token is None or time.monotonic() >= self._token_expires_at:
                return await self._login()
            return self._token

    @staticmethod
    def _unavailable(error: Exception) -> ToolFailure:
        logger.warning("mcp_upstream_unavailable exception=%s", type(error).__name__)
        return ToolFailure(ErrorCode.UPSTREAM_UNAVAILABLE, "La API de TrackFlow no respondió a tiempo.")

    async def _request(self, method: str, path: str, *, json: dict | None = None,
                       params: dict | None = None) -> Any:
        """Una llamada autenticada. Si el JWT caducó entre medias (401), se renueva una vez y se repite."""
        for attempt in range(2):
            token = await self._access_token(refresh=attempt > 0)
            try:
                async with self._client() as client:
                    response = await client.request(method, path, json=json, params=params,
                                                    headers={"Authorization": f"Bearer {token}"})
            except httpx.HTTPError as error:
                raise self._unavailable(error)
            if response.status_code != 401:
                return self._result(response)
        raise ToolFailure(ErrorCode.UPSTREAM_AUTH_FAILED, "La API de TrackFlow rechazó la cuenta de servicio.")

    @staticmethod
    def _result(response: httpx.Response) -> Any:
        status = response.status_code
        if 200 <= status < 300:
            return response.json()
        body = _json_or_none(response)
        if status == 404:
            raise ToolFailure(ErrorCode.NOT_FOUND, (body or {}).get("detail") or "No existe.")
        if status == 400 and isinstance(body, dict) and body.get("errors"):
            # El formato de errores del gestor de incidencias: [{field, code, message}, ...]
            errors = body["errors"]
            if any(item.get("code") == "invalid_transition" for item in errors):
                raise ToolFailure(ErrorCode.INVALID_TRANSITION, errors[0]["message"], details=errors)
            raise ToolFailure(ErrorCode.VALIDATION_ERROR, body.get("detail", "Campos no válidos."), details=errors)
        if status in (400, 422):
            raise ToolFailure(ErrorCode.VALIDATION_ERROR, "La API rechazó los datos enviados.",
                              details=[{"field": "body", "code": "invalid_value", "message": str((body or {}).get("detail"))}])
        logger.warning("mcp_upstream_error status=%s", status)
        raise ToolFailure(ErrorCode.UPSTREAM_UNAVAILABLE, f"La API de TrackFlow respondió {status}.")

    async def _get(self, path: str, params: dict | None = None) -> Any:
        return await self._request("GET", path, params=params)

    # ------------------------------------------------------------------
    # Incidents Manager (/api/incidents)
    # ------------------------------------------------------------------

    async def get_incident(self, incident_id: int) -> dict:
        return await self._get(f"/api/incidents/{incident_id}")

    async def list_incidents(self, filters: dict[str, str]) -> list[dict]:
        return await self._get("/api/incidents", params=filters)

    async def create_incident(self, incident: dict[str, str]) -> dict:
        return await self._request("POST", "/api/incidents", json=incident)

    async def update_incident_status(self, incident_id: int, status: str) -> dict:
        # El endpoint del CICLO DE VIDA, no un PATCH genérico sobre la incidencia.
        return await self._request("PATCH", f"/api/incidents/{incident_id}/status", json={"status": status})

    # ------------------------------------------------------------------
    # Inventario (/inventory): solo lectura, solo `_get`
    # ------------------------------------------------------------------

    async def list_products(self) -> list[dict]:
        return await self._get("/inventory/products")

    async def get_product(self, sku_id: int) -> dict:
        return await self._get(f"/inventory/products/{sku_id}")


def _json_or_none(response: httpx.Response) -> Any:
    try:
        return response.json()
    except ValueError:
        return None
