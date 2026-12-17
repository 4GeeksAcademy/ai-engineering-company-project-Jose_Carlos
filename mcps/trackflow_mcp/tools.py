"""Las tools del servidor MCP: lo que un cliente descubre con `tools/list`.

Cada tool declara, para que un agente sin contexto humano sepa qué puede y qué no puede hacer:
- name          un verbo + objeto, en snake_case (get_incident, update_incident_status...)
- title         el nombre legible
- description   qué hace, qué scope exige, qué devuelve, qué errores puede dar y cuándo NO usarla
- inputSchema   generado de la firma: tipos, valores permitidos (enum), límites y descripción por campo
- outputSchema  generado del modelo Pydantic que devuelve: el mismo schema que la API de TrackFlow
- annotations   readOnlyHint / destructiveHint / idempotentHint / openWorldHint

Los tipos de dominio NO se redefinen aquí: se importan de los schemas públicos de la API
(services/api/incident_models.py y services/schemas.py). Así los nombres de campo (`incident_id`,
`sku_id`, `branch`...) y los valores (`zaragoza_warehouse`, `in_progress`, `LA`...) son por
construcción los mismos que los de la API; si la API cambia un valor, el discovery cambia con ella.

Las tools no comprueban scopes ni registran logs: eso lo hace UNA vez, para todas, server.py.
"""

from __future__ import annotations

import unicodedata
from collections import Counter
from typing import Annotated, Any

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations
from pydantic import BaseModel, Field

from mcps.trackflow_mcp import scopes as s
from mcps.trackflow_mcp.api_client import TrackFlowApi
from mcps.trackflow_mcp.errors import ErrorCode, ToolFailure
from packages.shared.incident_model import DESCRIPTION_MAX_LENGTH, STATUS_TRANSITIONS, TITLE_MAX_LENGTH
from services.api.incident_models import Branch, Category, IncidentListItem, IncidentRead, Origin, Status
from services.schemas import Category as InventoryCategory
from services.schemas import SKURead, Warehouse

# Argumentos que delatan un intento de ESCRIBIR en el inventario. Si llegan a una tool de inventario,
# la respuesta es INVENTORY_READ_ONLY (no un «argumento desconocido»): el motivo real del rechazo.
# Incluye los campos de stock que la API ya rechaza en services/direct_stock_edit.py (un test lo comprueba).
INVENTORY_WRITE_FIELDS = (
    "current_stock", "stock", "stock_by_warehouse", "initial_stock", "quantity",
    "delta", "set_stock", "operation", "action", "changes", "reference", "exit_type",
)

READ_ONLY_MESSAGE = (
    "El inventario es de solo lectura a través de MCP: no se pueden crear productos, fijar stock ni "
    "registrar entradas o salidas. Los movimientos se registran en el backoffice de TrackFlow "
    "(/inventory/orders), que deja trazabilidad de quién y cuándo."
)

_TRANSITIONS = "; ".join(
    f"{current} → {', '.join(targets) if targets else '(final, sin cambios)'}"
    for current, targets in STATUS_TRANSITIONS.items()
)

# Lo que el servidor cuenta de sí mismo en `initialize` (campo `instructions`): el mapa general antes
# de mirar tool por tool.
INSTRUCTIONS = f"""\
Servidor MCP de TrackFlow (logística). Expone dos sistemas internos:

1) Incidents Manager (tickets de incidencias): consultar (get_incident, list_incidents), crear
   (create_incident) y cambiar el estado (update_incident_status).
   Ciclo de vida de `status`: {_TRANSITIONS}.
2) Inventario: SOLO CONSULTA (get_inventory_product, search_inventory_products). Cualquier intento de
   modificarlo, incluida la tool modify_inventory, se rechaza con INVENTORY_READ_ONLY.

Autorización OAuth 2.1 (Bearer JWT emitido por el proveedor de identidad que anuncia
/.well-known/oauth-protected-resource). Scopes: incidents:read, incidents:write, inventory:read.
Cada tool dice en su descripción qué scope exige. No existe inventory:write.

Errores de tool: resultado con isError=true y JSON {{"error": {{"code", "message", ...}}}}. Códigos:
INSUFFICIENT_SCOPE, VALIDATION_ERROR, INVALID_TRANSITION, NOT_FOUND, INVENTORY_READ_ONLY,
UNKNOWN_TOOL, UPSTREAM_UNAVAILABLE, UPSTREAM_AUTH_FAILED, INTERNAL_ERROR.
Los argumentos no declarados en el inputSchema se rechazan (VALIDATION_ERROR), no se ignoran.
"""

MAX_LIST_LIMIT = 100
MAX_SEARCH_LIMIT = 50


# ---------------------------------------------------------------------------
# Salidas que no son un schema de la API tal cual (resúmenes)
# ---------------------------------------------------------------------------

class IncidentListResult(BaseModel):
    total: int = Field(description="Cuántas incidencias cumplen los filtros (todas, no solo las devueltas).")
    by_status: dict[Status, int] = Field(description="Reparto por estado de TODAS las que cumplen los filtros.")
    returned: int = Field(description="Cuántas se devuelven en `incidents` (como mucho `limit`).")
    incidents: list[IncidentListItem] = Field(description="Las más recientes primero (created_at descendente).")


class ProductSearchResult(BaseModel):
    matches: int = Field(description="Cuántos productos coinciden con la búsqueda (todos).")
    returned: int = Field(description="Cuántos se devuelven en `products` (como mucho `limit`).")
    products: list[SKURead] = Field(description="Producto con su stock actual: `current_stock` es el de su almacén "
                                                "(`warehouse`); `stock_by_warehouse`, el desglose. Nunca se suman.")


def _plain(text: str) -> str:
    """Minúsculas y sin tildes: «Camiseta Algodón» y «camiseta algodon» deben coincidir."""
    decomposed = unicodedata.normalize("NFKD", text.lower())
    return "".join(char for char in decomposed if not unicodedata.combining(char))


READ_ONLY = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False)


def register_tools(mcp: FastMCP, api: TrackFlowApi) -> None:
    """Registra las 7 tools en `mcp`. Las funciones son finas: validar ya lo ha hecho el SDK (y server.py)."""

    # ------------------------------------------------------------------ Incidents Manager

    @mcp.tool(
        name=s.GET_INCIDENT, title="Consultar una incidencia", annotations=READ_ONLY, structured_output=True,
        description=(
            "Devuelve una incidencia (ticket) del Incidents Manager por su id, con su ESTADO ACTUAL "
            "(`status`: open, in_progress, resolved, discarded) y su fecha de última actualización.\n"
            "Scope: incidents:read. Errores: NOT_FOUND si el id no existe.\n"
            "Para buscar por filtros (estado, sede, categoría) usa list_incidents."
        ),
    )
    async def get_incident(
        incident_id: Annotated[int, Field(ge=1, description="Id numérico de la incidencia (p. ej. 42).")],
    ) -> IncidentRead:
        return IncidentRead.model_validate(await api.get_incident(incident_id))

    @mcp.tool(
        name=s.LIST_INCIDENTS, title="Listar incidencias", annotations=READ_ONLY, structured_output=True,
        description=(
            "Lista incidencias del Incidents Manager que cumplen TODOS los filtros dados (AND); sin filtros, "
            "todas. Devuelve el total, el reparto por estado y las `limit` más recientes.\n"
            "Scope: incidents:read. Errores: VALIDATION_ERROR si un filtro no es un valor permitido.\n"
            "Una sede por llamada: para «Zaragoza» llama con zaragoza_warehouse y con zaragoza_office."
        ),
    )
    async def list_incidents(
        status: Annotated[Status | None, Field(description="Estado del ticket.")] = None,
        origin: Annotated[Origin | None, Field(description="Quién la reportó: customer, branch o internal.")] = None,
        branch: Annotated[Branch | None, Field(description="Sede donde ocurrió.")] = None,
        category: Annotated[Category | None, Field(description="Tipo de incidencia.")] = None,
        limit: Annotated[int, Field(ge=1, le=MAX_LIST_LIMIT, description="Máximo de incidencias devueltas.")] = 20,
    ) -> IncidentListResult:
        filters = {key: value for key, value in
                   {"status": status, "origin": origin, "branch": branch, "category": category}.items() if value}
        incidents = await api.list_incidents(filters)   # la API ya las ordena: las más recientes primero
        return IncidentListResult(
            total=len(incidents),
            by_status=dict(Counter(incident["status"] for incident in incidents)),
            returned=min(limit, len(incidents)),
            incidents=[IncidentListItem.model_validate(incident) for incident in incidents[:limit]],
        )

    @mcp.tool(
        name=s.CREATE_INCIDENT, title="Crear una incidencia", structured_output=True,
        annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=False),
        description=(
            "Registra una incidencia NUEVA en el Incidents Manager. Nace siempre con status=open; el id, "
            "created_at y updated_at los pone el servidor. Para cambiar el estado después, usa "
            "update_incident_status.\n"
            "Scope: incidents:write. Errores: VALIDATION_ERROR (campo obligatorio vacío, demasiado largo o "
            "valor no permitido; `details` dice qué campo).\n"
            "No es idempotente: dos llamadas crean dos incidencias."
        ),
    )
    async def create_incident(
        title: Annotated[str, Field(min_length=1, max_length=TITLE_MAX_LENGTH, description="Resumen corto del problema.")],
        description: Annotated[str, Field(min_length=1, max_length=DESCRIPTION_MAX_LENGTH, description="Qué pasó, con los datos útiles (pedido, tracking...).")],
        category: Annotated[Category, Field(description="Tipo de incidencia.")],
        origin: Annotated[Origin, Field(description="Quién la reporta: customer (cliente), branch (sede) o internal.")],
        branch: Annotated[Branch, Field(description="Sede afectada.")],
    ) -> IncidentRead:
        created = await api.create_incident(
            {"title": title, "description": description, "category": category, "origin": origin, "branch": branch})
        return IncidentRead.model_validate(created)

    @mcp.tool(
        name=s.UPDATE_INCIDENT_STATUS, title="Cambiar el estado de una incidencia", structured_output=True,
        annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=False, openWorldHint=False),
        description=(
            "Avanza el estado de una incidencia por su CICLO DE VIDA (PATCH /api/incidents/{id}/status). "
            f"Transiciones permitidas: {_TRANSITIONS}. resolved y discarded son finales: no se pueden deshacer.\n"
            "Scope: incidents:write. Errores: NOT_FOUND (id inexistente), INVALID_TRANSITION (el cambio no está "
            "permitido desde el estado actual; el mensaje dice a cuáles sí), VALIDATION_ERROR.\n"
            "Solo cambia el estado: no edita título, descripción ni otros campos."
        ),
    )
    async def update_incident_status(
        incident_id: Annotated[int, Field(ge=1, description="Id numérico de la incidencia.")],
        status: Annotated[Status, Field(description="Estado nuevo.")],
    ) -> IncidentRead:
        return IncidentRead.model_validate(await api.update_incident_status(incident_id, status))

    # ------------------------------------------------------------------ Inventario (solo lectura)

    @mcp.tool(
        name=s.GET_INVENTORY_PRODUCT, title="Consultar un producto del inventario", annotations=READ_ONLY,
        structured_output=True,
        description=(
            "SOLO LECTURA. Devuelve un producto (SKU) del inventario por su id numérico (`sku_id`) con su stock "
            "actual: `current_stock` (en su almacén, `warehouse`: LA o ZGZ) y `stock_by_warehouse`.\n"
            "Scope: inventory:read. Errores: NOT_FOUND. Para buscar por nombre o código usa "
            "search_inventory_products. Enviar campos de stock (quantity, current_stock...) → INVENTORY_READ_ONLY."
        ),
    )
    async def get_inventory_product(
        sku_id: Annotated[int, Field(ge=1, description="Id numérico del SKU (el `id` de search_inventory_products).")],
    ) -> SKURead:
        return SKURead.model_validate(await api.get_product(sku_id))

    @mcp.tool(
        name=s.SEARCH_INVENTORY_PRODUCTS, title="Buscar productos en el inventario", annotations=READ_ONLY,
        structured_output=True,
        description=(
            "SOLO LECTURA. Busca productos cuyo nombre o código SKU contiene TODAS las palabras de `query` "
            "(sin distinguir mayúsculas ni tildes) y devuelve su stock actual.\n"
            "Scope: inventory:read. Sin coincidencias devuelve matches=0 (no es un error).\n"
            "No modifica nada: no existe ninguna tool para fijar stock o registrar movimientos."
        ),
    )
    async def search_inventory_products(
        query: Annotated[str, Field(min_length=2, max_length=100, description="Nombre o código SKU, o parte (p. ej. «zapatilla blanca 42»).")],
        warehouse: Annotated[Warehouse | None, Field(description="Solo productos de este almacén: LA (Los Ángeles) o ZGZ (Zaragoza).")] = None,
        category: Annotated[InventoryCategory | None, Field(description="Solo productos de esta categoría.")] = None,
        limit: Annotated[int, Field(ge=1, le=MAX_SEARCH_LIMIT, description="Máximo de productos devueltos.")] = 10,
    ) -> ProductSearchResult:
        words = _plain(query).split()
        matches = [
            product for product in (SKURead.model_validate(item) for item in await api.list_products())
            if all(word in _plain(f"{product.name} {product.sku}") for word in words)
            and (warehouse is None or product.warehouse == warehouse)
            and (category is None or product.category == category)
        ]
        return ProductSearchResult(matches=len(matches), returned=min(limit, len(matches)), products=matches[:limit])

    @mcp.tool(
        name=s.MODIFY_INVENTORY, title="Modificar inventario (NO PERMITIDO)", structured_output=False,
        annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False),
        description=(
            "NO PERMITIDO: esta tool existe para que el rechazo sea explícito y descubrible. SIEMPRE responde "
            "INVENTORY_READ_ONLY y no cambia nada, con cualquier argumento y cualquier token. "
            + READ_ONLY_MESSAGE
        ),
    )
    async def modify_inventory(
        sku_id: Annotated[int | None, Field(description="Ignorado: el inventario no se modifica por MCP.")] = None,
        changes: Annotated[dict[str, Any] | None, Field(description="Ignorado: el inventario no se modifica por MCP.")] = None,
    ) -> str:
        raise ToolFailure(ErrorCode.INVENTORY_READ_ONLY, READ_ONLY_MESSAGE)
