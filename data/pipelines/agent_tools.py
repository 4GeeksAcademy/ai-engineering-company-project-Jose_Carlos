"""Las tools del agente: datos EN TIEMPO REAL del Incidents Manager y del inventario, VÍA EL SERVIDOR MCP.

Tres tools, cada una hace UNA cosa y solo LEE (los nombres de nodo del grafo no cambian):

    get_incident(incident_id)                   → una incidencia por id    → MCP get_incident
    list_incidents(status, branches, category)  → incidencias filtradas    → MCP list_incidents (una llamada por sede)
    get_product_stock(product)                  → stock de un producto     → MCP search_inventory_products

Hito 27 — migración: hasta el hito 26 estas tools leían EN PROCESO de services.api.store y
services.inventory_service. Esa implementación se ELIMINÓ: ahora cada tool llama al servidor MCP de
TrackFlow (mcps/trackflow_mcp) con langchain-mcp-adapters (data/pipelines/agent_mcp_client.py), con un
token OAuth de Logto que solo trae scopes de lectura. El agente ya no tiene otro camino hacia los
gestores: un test comprueba que este módulo no importa ninguna capa de datos.

Lo que NO cambió (y por eso el grafo y el enrutamiento siguen igual):
- Los contratos de entrada y salida (GetIncidentInput, IncidentListOutput, ProductStockOutput...).
- El ToolResult con `status` (ok, not_found, unavailable, invalid_input): ninguna tool lanza excepciones.
- El timeout: cada llamada se ejecuta en un hilo y se espera como mucho TOOL_TIMEOUT_SECONDS (4 s). Si no
  responde a tiempo, status="unavailable" y el grafo sigue por su ruta de recuperación (tool_fallback).

Traducción de los errores del servidor MCP: NOT_FOUND → not_found; cualquier otro (UPSTREAM_UNAVAILABLE,
INSUFFICIENT_SCOPE, un 401, la red...) → unavailable. El agente nunca inventa un dato que no recibió.
"""

from __future__ import annotations

import logging
import os
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from typing import Any, Callable, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from services.api.incident_models import Branch, Category, IncidentRead, Status
from services.schemas import SKURead, Warehouse

# Solo los CONTRATOS públicos de la API (schemas Pydantic). Ningún acceso a datos: eso es del servidor MCP.

logger = logging.getLogger("rag.agent.tools")

GET_INCIDENT = "get_incident"
LIST_INCIDENTS = "list_incidents"
GET_PRODUCT_STOCK = "get_product_stock"
TOOLS = (GET_INCIDENT, LIST_INCIDENTS, GET_PRODUCT_STOCK)

# Las ÚNICAS tools del servidor MCP que el agente invoca (todas de solo lectura). Un test lo comprueba.
MCP_GET_INCIDENT = "get_incident"
MCP_LIST_INCIDENTS = "list_incidents"
MCP_SEARCH_PRODUCTS = "search_inventory_products"
READ_ONLY_MCP_TOOLS = {MCP_GET_INCIDENT, MCP_LIST_INCIDENTS, MCP_SEARCH_PRODUCTS}

# call_mcp(nombre_de_tool, argumentos) → structuredContent, o lanza McpToolError / un error de red.
McpCall = Callable[[str, dict[str, Any]], dict[str, Any]]

DEFAULT_TOOL_TIMEOUT_SECONDS = 4.0
MAX_LISTED_INCIDENTS = 10
MAX_PRODUCT_MATCHES = 5

# Hilos para las llamadas con timeout. Compartido: si un servicio se queda colgado, como mucho
# ocupa estos 8 hilos; las corridas siguientes seguirían respondiendo «no disponible» a los 4 s.
_EXECUTOR = ThreadPoolExecutor(max_workers=8, thread_name_prefix="agent-tool")


def tool_timeout_seconds() -> float:
    """El timeout de las tools: AGENT_TOOL_TIMEOUT_SECONDS o 4 s. Leído en cada llamada (tests)."""
    raw = os.getenv("AGENT_TOOL_TIMEOUT_SECONDS", "").strip()
    return float(raw) if raw else DEFAULT_TOOL_TIMEOUT_SECONDS


# ---------------------------------------------------------------------------
# 1. Contratos tipados: entrada y salida de cada tool
# ---------------------------------------------------------------------------

class _Input(BaseModel):
    model_config = ConfigDict(extra="forbid")   # un argumento desconocido es un error, no se ignora


class GetIncidentInput(_Input):
    incident_id: int = Field(ge=1, description="Id numérico de la incidencia (ticket).")


class ListIncidentsInput(_Input):
    status: Status | None = Field(None, description="open, in_progress, resolved o discarded.")
    branches: list[Branch] = Field(default_factory=list,
                                   description="Sedes (OR). Vacío = todas. Zaragoza = zaragoza_warehouse + zaragoza_office.")
    category: Category | None = None


class ProductStockInput(_Input):
    product: str = Field(min_length=2, max_length=100, description="Nombre o código SKU (o parte de él).")


class IncidentBrief(BaseModel):
    """Una fila del listado, sin la descripción (para no llenar el prompt)."""
    id: int
    title: str
    category: Category
    status: Status
    branch: Branch
    created_at: str


class IncidentListOutput(BaseModel):
    total: int = Field(description="Cuántas incidencias cumplen los filtros (todas, no solo las listadas).")
    by_status: dict[str, int]
    incidents: list[IncidentBrief] = Field(description=f"Las {MAX_LISTED_INCIDENTS} más recientes.")


class ProductStock(BaseModel):
    sku: str
    name: str
    client_name: str
    warehouse: Warehouse
    current_stock: int
    stock_by_warehouse: dict[Warehouse, int]


class ProductStockOutput(BaseModel):
    matches: int
    products: list[ProductStock]


ToolStatus = Literal["ok", "not_found", "unavailable", "invalid_input"]


class ToolResult(BaseModel):
    """Lo que devuelve SIEMPRE una tool, haya ido bien o mal."""
    tool: str
    input: dict[str, Any]                 # los argumentos que recibió (ya validados, o tal cual si no)
    status: ToolStatus
    output: dict[str, Any] | None = None  # solo con status="ok": IncidentRead, IncidentListOutput o ProductStockOutput
    exception: str | None = None          # solo el TIPO de excepción, nunca su texto
    duration_ms: float


class _NotFound(Exception):
    """El servicio respondió, pero lo buscado no existe."""


def _call(call_mcp: McpCall | None, tool: str, args: dict[str, Any]) -> dict[str, Any]:
    """Llama a una tool del servidor MCP; NOT_FOUND se convierte en _NotFound (el resto sube tal cual)."""
    from data.pipelines import agent_mcp_client   # importado al usarse: los tests inyectan call_mcp

    try:
        return (call_mcp or agent_mcp_client.call_tool)(tool, args)
    except agent_mcp_client.McpToolError as error:
        if error.code == "NOT_FOUND":
            raise _NotFound() from error
        raise


# ---------------------------------------------------------------------------
# 2. El envoltorio común: validar entrada → llamar con timeout → clasificar el resultado
# ---------------------------------------------------------------------------

def _run(tool: str, input_model: type[_Input], args: dict[str, Any], call: Callable[[Any], BaseModel],
         timeout: float | None) -> ToolResult:
    started = time.perf_counter()

    def result(status: ToolStatus, *, used: dict, output: BaseModel | None = None, exception: str | None = None):
        return ToolResult(tool=tool, input=used, status=status, exception=exception,
                          output=output.model_dump(mode="json") if output is not None else None,
                          duration_ms=round((time.perf_counter() - started) * 1000, 1))

    try:
        params = input_model.model_validate(args)
    except ValidationError:
        return result("invalid_input", used=dict(args), exception="ValidationError")
    used = params.model_dump(mode="json")
    seconds = tool_timeout_seconds() if timeout is None else timeout
    future = _EXECUTOR.submit(call, params)
    try:
        output = future.result(timeout=seconds)
    except FutureTimeout:
        logger.warning("agent_tool_timeout tool=%s timeout_s=%.1f", tool, seconds)
        return result("unavailable", used=used, exception="TimeoutError")
    except _NotFound:
        return result("not_found", used=used)
    except Exception as error:  # noqa: BLE001 - servidor MCP caído, 401, API caída (UPSTREAM_UNAVAILABLE)...
        logger.warning("agent_tool_failed tool=%s exception=%s detail=%s", tool, type(error).__name__, error)
        return result("unavailable", used=used, exception=type(error).__name__)
    return result("ok", used=used, output=output)


# ---------------------------------------------------------------------------
# 3. Las tools (cada una, una llamada a una tool de SOLO LECTURA del servidor MCP)
# ---------------------------------------------------------------------------

def get_incident(args: dict[str, Any], *, call_mcp: McpCall | None = None,
                 timeout: float | None = None) -> ToolResult:
    """Una incidencia por su id, con su estado actual."""
    def call(params: GetIncidentInput) -> IncidentRead:
        return IncidentRead.model_validate(_call(call_mcp, MCP_GET_INCIDENT, {"incident_id": params.incident_id}))

    return _run(GET_INCIDENT, GetIncidentInput, args, call, timeout)


def list_incidents(args: dict[str, Any], *, call_mcp: McpCall | None = None,
                   timeout: float | None = None) -> ToolResult:
    """Las incidencias que cumplen los filtros: el total, el reparto por estado y las más recientes.

    El servidor MCP filtra por UNA sede (como GET /api/incidents); varias sedes (Zaragoza = almacén +
    oficina) son una llamada por sede, y aquí se juntan: las sedes no se solapan, así que se suman.
    """
    def call(params: ListIncidentsInput) -> IncidentListOutput:
        base = {key: value for key, value in {"status": params.status, "category": params.category}.items() if value}
        total, by_status, incidents = 0, Counter(), []
        for branch in params.branches or [None]:
            page = _call(call_mcp, MCP_LIST_INCIDENTS,
                         {**base, **({"branch": branch} if branch else {}), "limit": MAX_LISTED_INCIDENTS})
            total += page["total"]
            by_status.update(page["by_status"])
            incidents.extend(page["incidents"])
        # El mismo orden que GET /api/incidents: las más recientes primero.
        incidents.sort(key=lambda incident: (incident["created_at"], incident["id"]), reverse=True)
        return IncidentListOutput(total=total, by_status=dict(by_status),
                                  incidents=[IncidentBrief.model_validate(i) for i in incidents[:MAX_LISTED_INCIDENTS]])

    return _run(LIST_INCIDENTS, ListIncidentsInput, args, call, timeout)


def get_product_stock(args: dict[str, Any], *, call_mcp: McpCall | None = None,
                      timeout: float | None = None) -> ToolResult:
    """El stock actual de los productos cuyo nombre o código SKU contiene TODAS las palabras buscadas."""
    def call(params: ProductStockInput) -> ProductStockOutput:
        found = _call(call_mcp, MCP_SEARCH_PRODUCTS, {"query": params.product, "limit": MAX_PRODUCT_MATCHES})
        if not found["matches"]:
            raise _NotFound()
        return ProductStockOutput(matches=found["matches"], products=[
            ProductStock.model_validate(SKURead.model_validate(product).model_dump()) for product in found["products"]])

    return _run(GET_PRODUCT_STOCK, ProductStockInput, args, call, timeout)
