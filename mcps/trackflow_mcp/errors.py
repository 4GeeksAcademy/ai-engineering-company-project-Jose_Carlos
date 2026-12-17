"""Los errores que puede ver un cliente MCP: códigos estables, nunca un «error» genérico.

Hay DOS capas, y cada fallo sale por la suya:

1. Capa HTTP (antes de llegar a MCP): la responde el middleware de MCP Auth (mcpauth).

    401  missing_auth_header / invalid_auth_header_format / missing_bearer_token
         invalid_token / token_verification_failed / invalid_issuer / invalid_audience
         Lleva `WWW-Authenticate: Bearer ... resource_metadata="<url de la metadata>"`: así un
         cliente sin token descubre DÓNDE pedir uno (RFC 9728).

2. Capa de tool (el token es válido; la petición MCP llega): un resultado con `isError: true`.
   El texto y `structuredContent` llevan el mismo JSON:

    {"error": {"code": "INSUFFICIENT_SCOPE", "message": "...", "required_scopes": [...], "details": [...]}}

Un error de tool NO es un error de protocolo: la sesión sigue viva y el cliente (o el LLM) puede leer
el código y corregir la llamada. Por eso aquí no se usan los errores JSON-RPC (-32xxx), salvo los del
propio protocolo (método inexistente, JSON mal formado), que responde el SDK.
"""

from __future__ import annotations

import json
from enum import Enum
from typing import Any

from mcp.types import CallToolResult, TextContent


class ErrorCode(str, Enum):
    INSUFFICIENT_SCOPE = "INSUFFICIENT_SCOPE"          # al token le falta el scope de esa tool
    VALIDATION_ERROR = "VALIDATION_ERROR"              # argumentos con tipo/valor/campo no válido
    INVALID_TRANSITION = "INVALID_TRANSITION"          # cambio de estado fuera del ciclo de vida
    NOT_FOUND = "NOT_FOUND"                            # la incidencia o el SKU no existe
    INVENTORY_READ_ONLY = "INVENTORY_READ_ONLY"        # cualquier intento de modificar el inventario
    UNKNOWN_TOOL = "UNKNOWN_TOOL"                      # el nombre no es una tool de este servidor
    UPSTREAM_UNAVAILABLE = "UPSTREAM_UNAVAILABLE"      # la API de TrackFlow no respondió (o 5xx)
    UPSTREAM_AUTH_FAILED = "UPSTREAM_AUTH_FAILED"      # la cuenta de servicio no pudo iniciar sesión
    INTERNAL_ERROR = "INTERNAL_ERROR"                  # fallo inesperado del servidor MCP


# Qué significa cada código y qué puede hacer el cliente. Va al README y a las instrucciones del
# servidor (lo que ve cualquier cliente en `initialize`): el catálogo de errores es parte del contrato.
ERROR_CATALOG: dict[ErrorCode, str] = {
    ErrorCode.INSUFFICIENT_SCOPE: "El token no trae el scope que exige la tool (ver required_scopes). Pide un token con ese scope.",
    ErrorCode.VALIDATION_ERROR: "Algún argumento no es válido (details: field, code, message). Corrige la llamada.",
    ErrorCode.INVALID_TRANSITION: "El cambio de estado no respeta el ciclo de vida: open→in_progress|discarded, in_progress→resolved|discarded; resolved y discarded son finales.",
    ErrorCode.NOT_FOUND: "La incidencia o el producto no existe.",
    ErrorCode.INVENTORY_READ_ONLY: "El inventario es de solo lectura por MCP. Las altas y los movimientos de stock se registran en el backoffice.",
    ErrorCode.UNKNOWN_TOOL: "No existe esa tool. Llama a tools/list.",
    ErrorCode.UPSTREAM_UNAVAILABLE: "El servicio de TrackFlow no respondió. Reintenta más tarde.",
    ErrorCode.UPSTREAM_AUTH_FAILED: "El servidor MCP no pudo autenticarse en la API de TrackFlow (configuración del servidor).",
    ErrorCode.INTERNAL_ERROR: "Error inesperado del servidor MCP.",
}


class ToolFailure(Exception):
    """Un fallo controlado de una tool. server.py lo convierte en un CallToolResult con isError."""

    def __init__(self, code: ErrorCode, message: str, *, details: list[dict[str, Any]] | None = None,
                 required_scopes: list[str] | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details
        self.required_scopes = required_scopes

    def payload(self) -> dict[str, Any]:
        error: dict[str, Any] = {"code": self.code.value, "message": self.message}
        if self.required_scopes is not None:
            error["required_scopes"] = self.required_scopes
        if self.details:
            error["details"] = self.details
        return {"error": error}

    def to_result(self) -> CallToolResult:
        payload = self.payload()
        return CallToolResult(
            content=[TextContent(type="text", text=json.dumps(payload, ensure_ascii=False))],
            structuredContent=payload,
            isError=True,
        )
