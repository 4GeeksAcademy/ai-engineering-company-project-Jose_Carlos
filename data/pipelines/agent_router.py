"""El enrutador del agente (hito 26): decide, a partir de la pregunta, qué fuentes hacen falta.

    plan_route("¿En qué estado está la incidencia 42?")
    → RoutePlan(use_rag=False, incident_id=42, incident_filters=None, product=None, reason="...")

Fuentes posibles (el usuario nunca las nombra; las elige el modelo):

    use_rag           la base de conocimiento (políticas, SLA, tarifas, transportistas): lo ESTÁNDAR
    incident_id       get_incident: el estado actual de UNA incidencia concreta
    incident_filters  list_incidents: cuántas / cuáles incidencias cumplen unos filtros
    product           get_product_stock: el stock actual de un producto

Se pueden combinar (RAG + tool, o varias tools). El modelo responde un JSON (JSON mode de la API
compatible con OpenAI) que se valida con Pydantic: si la llamada falla o el JSON no es válido,
plan_route() lanza RouterError y el nodo del grafo recurre al plan por defecto (solo RAG).
"""

from __future__ import annotations

import json
import logging

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from data.process.rag import RagConfigError, get_openai_client, get_settings
from packages.shared.incident_model import BRANCHES, CATEGORIES, STATUSES
from services.api.incident_models import Branch, Category, Status

logger = logging.getLogger("rag.agent.router")


class RouterError(RuntimeError):
    """El enrutador no pudo decidir (LLM caído, JSON inválido...)."""


class IncidentFilters(BaseModel):
    model_config = ConfigDict(extra="ignore")
    status: Status | None = None
    branches: list[Branch] = Field(default_factory=list)
    category: Category | None = None


class RoutePlan(BaseModel):
    """La decisión del enrutador: qué fuentes consultar y con qué argumentos."""
    model_config = ConfigDict(extra="ignore")

    use_rag: bool = False
    incident_id: int | None = Field(None, ge=1)
    incident_filters: IncidentFilters | None = None
    product: str | None = Field(None, min_length=2, max_length=100)
    reason: str = ""

    @model_validator(mode="after")
    def _at_least_one_source(self) -> "RoutePlan":
        # Si el modelo no elige nada (un saludo, una pregunta rara), se busca en la base de
        # conocimiento: el modelo de generación dirá con honestidad si no hay información.
        if not (self.incident_id or self.incident_filters or self.product):
            self.use_rag = True
        return self


ROUTER_PROMPT = f"""\
Eres el enrutador del asistente interno de TrackFlow (logística de última milla, almacenes en Los \
Ángeles y Zaragoza). NO respondes la pregunta: decides qué fuentes hay que consultar para \
responderla. Devuelve SOLO un objeto JSON.

Fuentes:
- "use_rag" (true/false): la base de conocimiento con los acuerdos ESTÁNDAR de TrackFlow: SLA y \
plazos de entrega, política de devoluciones, transportistas y cobertura, tarifas de almacenamiento, \
quién aprueba qué. Úsala para preguntas sobre cómo funciona TrackFlow en general.
- "incident_id" (entero o null): el estado ACTUAL de UNA incidencia/ticket concreto cuyo número da \
la pregunta («incidencia 42», «ticket #42», «la 42»).
- "incident_filters" (objeto o null): cuántas o cuáles incidencias cumplen unos filtros, en tiempo \
real. Claves (omite las que no se pidan):
    "status": uno de {list(STATUSES)} (abierta=open, en curso=in_progress, resuelta=resolved, \
descartada=discarded)
    "branches": lista con valores de {list(BRANCHES)} (Zaragoza sin más detalle = las dos de \
Zaragoza; Los Ángeles = las dos de LA)
    "category": una de {list(CATEGORIES)}
- "product" (texto o null): el stock ACTUAL de un producto del inventario; pon el nombre o código \
del producto tal como lo escribe el usuario, sin palabras como «stock» o «unidades».

Reglas:
1. Estado de incidencias o stock = datos que cambian: SIEMPRE con la tool, nunca con use_rag.
2. use_rag=true solo si además hace falta una política o regla estándar (puede combinarse con tools).
3. Si la pregunta no encaja en nada, use_rag=true.
4. "reason": una frase corta explicando la decisión.

Formato exacto:
{{"use_rag": false, "incident_id": null, "incident_filters": null, "product": null, "reason": "..."}}

Ejemplos:
«¿En qué estado está la incidencia 17?» → {{"use_rag": false, "incident_id": 17, \
"incident_filters": null, "product": null, "reason": "estado de un ticket concreto"}}
«¿Cuál es la ventana de devolución estándar?» → {{"use_rag": true, "incident_id": null, \
"incident_filters": null, "product": null, "reason": "política estándar de devoluciones"}}
«¿Cuántas incidencias abiertas hay en Zaragoza?» → {{"use_rag": false, "incident_id": null, \
"incident_filters": {{"status": "open", "branches": ["zaragoza_warehouse", "zaragoza_office"]}}, \
"product": null, "reason": "recuento de incidencias en tiempo real"}}
«¿Tenemos stock de la zapatilla blanca talla 42?» → {{"use_rag": false, "incident_id": null, \
"incident_filters": null, "product": "zapatilla blanca talla 42", "reason": "stock actual"}}
«La incidencia 8 es una devolución internacional, ¿quién la gestiona?» → {{"use_rag": true, \
"incident_id": 8, "incident_filters": null, "product": null, "reason": "estado del ticket y política \
de devoluciones internacionales"}}"""


def parse_plan(raw: str) -> RoutePlan:
    """El texto del modelo → RoutePlan. Tolera ```json ... ``` alrededor; RouterError si no es válido."""
    text = (raw or "").strip()
    if text.startswith("```"):
        text = text.strip("`").removeprefix("json").strip()
    try:
        return RoutePlan.model_validate(json.loads(text))
    except (json.JSONDecodeError, ValidationError) as error:
        raise RouterError(f"El enrutador devolvió un plan inválido: {type(error).__name__}") from error


def plan_route(question: str, *, llm=None) -> RoutePlan:
    """Pide al modelo de chat (RAG_GENERATION_MODEL) el plan para esta pregunta."""
    settings = get_settings()
    if not settings.generation_model:
        raise RagConfigError("Falta RAG_GENERATION_MODEL en .env (el modelo que también enruta)")
    llm = llm or get_openai_client()
    try:
        completion = llm.chat.completions.create(
            model=settings.generation_model,
            messages=[{"role": "system", "content": ROUTER_PROMPT},
                      {"role": "user", "content": question}],
            temperature=0,                                   # la misma pregunta, la misma ruta
            response_format={"type": "json_object"},         # JSON mode: el modelo solo puede devolver JSON
        )
    except Exception as error:  # noqa: BLE001
        raise RouterError(f"El enrutador no respondió: {type(error).__name__}") from error
    raw = completion.choices[0].message.content if completion.choices else ""
    plan = parse_plan(raw)
    logger.info("agent_route use_rag=%s incident_id=%s filters=%s product=%s",
                plan.use_rag, plan.incident_id, plan.incident_filters, plan.product)
    return plan
