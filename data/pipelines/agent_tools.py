"""Las tools del agente (hito 26): datos EN TIEMPO REAL del gestor de incidencias y del inventario.

Tres tools, cada una hace UNA cosa y solo LEE:

    get_incident(incident_id)                        → una incidencia por id       (gestor de incidencias)
    list_incidents(status, branches, category)       → incidencias filtradas       (gestor de incidencias)
    get_product_stock(product)                       → stock de un producto        (gestor de inventario)

Cómo leen: EN PROCESO, a través de la capa de servicio que ya usan los endpoints (no por HTTP):

    get_incident       → services.api.store.get_incident_by_id   (lo mismo que GET /api/incidents/{id})
    list_incidents     → services.api.store.get_all_incidents    (lo mismo que GET /api/incidents)
    get_product_stock  → services.inventory_service.list_skus    (lo mismo que GET /inventory/products)

El agente y los dos gestores viven en el mismo paquete y en el mismo proceso de FastAPI, así que
la tool llama directamente a esas funciones: siempre el dato actual (TinyDB y Supabase, sin la
caché de 5 minutos del endpoint de inventario), sin credenciales (no se pasa por HTTP, no hay JWT
que validar) y sin datos simulados. La salida se valida con los mismos schemas públicos de la
API (IncidentRead, SKURead): la tool no ve más campos de los que vería un cliente HTTP.

Solo lectura: este módulo solo puede usar las funciones de READ_ONLY_FUNCTIONS. Un test
(tests/pipelines/test_agent_tools.py) recorre su código y falla si aparece cualquier otra.

Timeout: cada llamada se ejecuta en un hilo y se espera como mucho TOOL_TIMEOUT_SECONDS (4 s). Si no
responde a tiempo, la tool devuelve status="unavailable" y el grafo sigue por su ruta de fallback;
el hilo atascado termina por su cuenta (Python no puede matar un hilo), sin bloquear la corrida.

Ninguna tool lanza excepciones: siempre devuelven un ToolResult con su `status`.
"""

from __future__ import annotations

import logging
import os
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from typing import Any, Callable, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from services.api.incident_models import Branch, Category, IncidentRead, Status
from services.schemas import SKURead, Warehouse

logger = logging.getLogger("rag.agent.tools")

GET_INCIDENT = "get_incident"
LIST_INCIDENTS = "list_incidents"
GET_PRODUCT_STOCK = "get_product_stock"
TOOLS = (GET_INCIDENT, LIST_INCIDENTS, GET_PRODUCT_STOCK)

# Las ÚNICAS funciones de los servicios que este módulo puede llamar (todas de lectura).
READ_ONLY_FUNCTIONS = {"get_incident_by_id", "get_all_incidents", "list_skus"}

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
    except Exception as error:  # noqa: BLE001 - servicio caído, archivo ilegible, Supabase sin red...
        logger.warning("agent_tool_failed tool=%s exception=%s detail=%s", tool, type(error).__name__, error)
        return result("unavailable", used=used, exception=type(error).__name__)
    return result("ok", used=used, output=output)


# ---------------------------------------------------------------------------
# 3. Lectores por defecto: la capa de servicio real (importada al usarse, no al importar el módulo)
# ---------------------------------------------------------------------------

def _read_incident(incident_id: int) -> dict | None:
    from services.api import store   # abre TinyDB: solo cuando de verdad se consulta

    return store.get_incident_by_id(incident_id)


def _read_all_incidents() -> list[dict]:
    from services.api import store

    return store.get_all_incidents()


def _read_products() -> list[SKURead]:
    from sqlmodel import Session

    from services import inventory_service
    from services.database import engine

    with Session(engine) as db:      # una sesión propia, de solo lectura: no hay commit
        return inventory_service.list_skus(db)


# ---------------------------------------------------------------------------
# 4. Las tools
# ---------------------------------------------------------------------------

def get_incident(args: dict[str, Any], *, read_incident: Callable[[int], dict | None] | None = None,
                 timeout: float | None = None) -> ToolResult:
    """Una incidencia por su id, con su estado actual."""
    def call(params: GetIncidentInput) -> IncidentRead:
        incident = (read_incident or _read_incident)(params.incident_id)
        if incident is None:
            raise _NotFound()
        return IncidentRead.model_validate(incident)

    return _run(GET_INCIDENT, GetIncidentInput, args, call, timeout)


def list_incidents(args: dict[str, Any], *, read_all: Callable[[], list[dict]] | None = None,
                   timeout: float | None = None) -> ToolResult:
    """Las incidencias que cumplen los filtros: el total, el reparto por estado y las más recientes."""
    def call(params: ListIncidentsInput) -> IncidentListOutput:
        matching = [
            incident for incident in (read_all or _read_all_incidents)()
            if (params.status is None or incident["status"] == params.status)
            and (not params.branches or incident["branch"] in params.branches)
            and (params.category is None or incident["category"] == params.category)
        ]
        # El mismo orden que GET /api/incidents: las más recientes primero.
        matching.sort(key=lambda incident: (incident["created_at"], incident["id"]), reverse=True)
        by_status: dict[str, int] = {}
        for incident in matching:
            by_status[incident["status"]] = by_status.get(incident["status"], 0) + 1
        return IncidentListOutput(total=len(matching), by_status=by_status,
                                  incidents=[IncidentBrief.model_validate(i) for i in matching[:MAX_LISTED_INCIDENTS]])

    return _run(LIST_INCIDENTS, ListIncidentsInput, args, call, timeout)


def _plain(text: str) -> str:
    """Minúsculas y sin tildes: «Camiseta Algodón» y «camiseta algodon» deben coincidir."""
    decomposed = unicodedata.normalize("NFKD", text.lower())
    return "".join(char for char in decomposed if not unicodedata.combining(char))


def get_product_stock(args: dict[str, Any], *, read_products: Callable[[], list[SKURead]] | None = None,
                      timeout: float | None = None) -> ToolResult:
    """El stock actual de los productos cuyo nombre o código SKU contiene TODAS las palabras buscadas."""
    def call(params: ProductStockInput) -> ProductStockOutput:
        words = _plain(params.product).split()
        matches = [
            product for product in (read_products or _read_products)()
            if all(word in _plain(f"{product.name} {product.sku}") for word in words)
        ]
        if not matches:
            raise _NotFound()
        return ProductStockOutput(matches=len(matches), products=[
            ProductStock.model_validate(product.model_dump()) for product in matches[:MAX_PRODUCT_MATCHES]])

    return _run(GET_PRODUCT_STOCK, ProductStockInput, args, call, timeout)
