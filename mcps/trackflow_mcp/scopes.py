"""Scopes OAuth del servidor MCP y qué exige cada tool: el mínimo privilegio, escrito en una tabla.

    incidents:read    consultar incidencias (detalle, estado, listados)
    incidents:write   crear incidencias y cambiar su estado por el ciclo de vida
    inventory:read    consultar el catálogo y el stock

No existe `inventory:write`, y no por olvido: el inventario es de solo lectura por diseño. Ningún
token puede traer ese permiso porque Logto no lo emite (no está definido en el API resource) y este
servidor no lo anuncia en `scopes_supported`.

Denegar por defecto: una tool que no aparezca en TOOL_SCOPES no se puede llamar (server.py devuelve
INSUFFICIENT_SCOPE) y un test falla si se registra una tool sin declarar aquí su scope.
"""

from __future__ import annotations

INCIDENTS_READ = "incidents:read"
INCIDENTS_WRITE = "incidents:write"
INVENTORY_READ = "inventory:read"

ALL_SCOPES = (INCIDENTS_READ, INCIDENTS_WRITE, INVENTORY_READ)

# Nombres de las tools (constantes: los usan tools.py, el agente y los tests).
GET_INCIDENT = "get_incident"
LIST_INCIDENTS = "list_incidents"
CREATE_INCIDENT = "create_incident"
UPDATE_INCIDENT_STATUS = "update_incident_status"
GET_INVENTORY_PRODUCT = "get_inventory_product"
SEARCH_INVENTORY_PRODUCTS = "search_inventory_products"
MODIFY_INVENTORY = "modify_inventory"

# tool → scopes que el token DEBE traer (todos). Una tupla vacía es una decisión explícita, no un
# hueco: modify_inventory se rechaza SIEMPRE con INVENTORY_READ_ONLY, tenga el token los scopes que
# tenga, para que el motivo del rechazo sea el verdadero (el inventario no se edita) y no un
# «te falta un permiso» que haría pensar que con otro token sí se podría.
TOOL_SCOPES: dict[str, tuple[str, ...]] = {
    GET_INCIDENT: (INCIDENTS_READ,),
    LIST_INCIDENTS: (INCIDENTS_READ,),
    CREATE_INCIDENT: (INCIDENTS_WRITE,),
    UPDATE_INCIDENT_STATUS: (INCIDENTS_WRITE,),
    GET_INVENTORY_PRODUCT: (INVENTORY_READ,),
    SEARCH_INVENTORY_PRODUCTS: (INVENTORY_READ,),
    MODIFY_INVENTORY: (),
}

INVENTORY_TOOLS = (GET_INVENTORY_PRODUCT, SEARCH_INVENTORY_PRODUCTS, MODIFY_INVENTORY)


def missing_scopes(tool: str, granted: list[str] | tuple[str, ...] | set[str]) -> list[str] | None:
    """Los scopes que le faltan al token para `tool` ([] = puede). None = tool sin declarar (denegar)."""
    if tool not in TOOL_SCOPES:
        return None
    return [scope for scope in TOOL_SCOPES[tool] if scope not in set(granted)]
