# Hito 26 — Tools en tiempo real: el agente decide entre el RAG, las tools o ambos

Este documento explica, paso a paso y sin dar nada por sabido, cómo se dio al agente del hito 25
**tres tools** que leen datos actuales del gestor de incidencias y del inventario, y cómo el propio
agente **decide** cuándo usar cada fuente. Como en los hitos anteriores, está pensado para que
**puedas rehacerlo tú**: qué es cada pieza, qué se decidió y por qué, cómo se prueba, cómo leer lo
que devuelve y qué errores aparecieron.

- Punto de partida: [hito_25.md](hito_25.md) (el grafo de LangGraph: nodos, checkpoints, trace).
- Rama: `feature/agent-tools` (sale de `feature/langgraph-agent-base`).

| Commit | Paso |
|---|---|
| `ddbd629` | Pasos 3-5 — Las tools de solo lectura (`data/pipelines/agent_tools.py`) y sus tests |
| `662e0f3` | Pasos 6-7 — El enrutador (`data/pipelines/agent_router.py`) y los datos de las tools en el prompt |
| `a22d2ee` | Pasos 8-11 — El grafo con tools, ruta de recuperación, trace y evals |
| (este documento) | `hito_26.md` |

---

## Índice

1. [El encargo](#1-el-encargo)
2. [Por qué una tool y no meter los tickets en el RAG](#2-por-qué-una-tool-y-no-meter-los-tickets-en-el-rag)
3. [Las decisiones que se tomaron (y quién las tomó)](#3-las-decisiones-que-se-tomaron-y-quién-las-tomó)
4. [HTTP o en proceso: cómo elegir según la arquitectura](#4-http-o-en-proceso-cómo-elegir-según-la-arquitectura)
5. [Conceptos nuevos: tool, enrutador, reducer, fallback](#5-conceptos-nuevos-tool-enrutador-reducer-fallback)
6. [Mapa del proyecto: qué va en cada archivo](#6-mapa-del-proyecto-qué-va-en-cada-archivo)
7. [Paso 1 — Conocer los servicios que vas a leer](#7-paso-1--conocer-los-servicios-que-vas-a-leer)
8. [Paso 2 — Diseñar el grafo nuevo en papel](#8-paso-2--diseñar-el-grafo-nuevo-en-papel)
9. [Paso 3 — Los contratos tipados de las tools](#9-paso-3--los-contratos-tipados-de-las-tools)
10. [Paso 4 — Timeout y solo lectura](#10-paso-4--timeout-y-solo-lectura)
11. [Paso 5 — Las tres tools](#11-paso-5--las-tres-tools)
12. [Paso 6 — El enrutador: un LLM que devuelve JSON](#12-paso-6--el-enrutador-un-llm-que-devuelve-json)
13. [Paso 7 — Los datos de las tools en el prompt](#13-paso-7--los-datos-de-las-tools-en-el-prompt)
14. [Paso 8 — El estado nuevo y los reducers](#14-paso-8--el-estado-nuevo-y-los-reducers)
15. [Paso 9 — Nodos y aristas condicionales](#15-paso-9--nodos-y-aristas-condicionales)
16. [Paso 10 — La ruta de recuperación](#16-paso-10--la-ruta-de-recuperación)
17. [Paso 11 — El trace: qué fuente, en qué orden](#17-paso-11--el-trace-qué-fuente-en-qué-orden)
18. [Paso 12 — Tests y evals](#18-paso-12--tests-y-evals)
19. [Cómo probarlo tú](#19-cómo-probarlo-tú)
20. [Cómo interpretar las respuestas](#20-cómo-interpretar-las-respuestas)
21. [Cómo se comprobó](#21-cómo-se-comprobó)
22. [Errores y sorpresas por el camino](#22-errores-y-sorpresas-por-el-camino)
23. [Notas para el PR (autenticación)](#23-notas-para-el-pr-autenticación)
24. [Lo que queda pendiente](#24-lo-que-queda-pendiente)
25. [Archivos creados y modificados](#25-archivos-creados-y-modificados)
26. [Checklist del encargo](#26-checklist-del-encargo)
27. [Lecciones clave](#27-lecciones-clave)
28. [Preguntas de repaso](#28-preguntas-de-repaso)
29. [Ejercicios para practicar](#29-ejercicios-para-practicar)
30. [Glosario](#30-glosario)

---

## 1. El encargo

El asistente del hito 25 solo sabe lo que está en la base de conocimiento: los acuerdos
**estándar** (SLA, devoluciones, transportistas, tarifas). Pero muchas preguntas del equipo
comercial y de soporte son sobre **datos que cambian**:

- «¿En qué estado está la incidencia 42?» → el gestor de incidencias.
- «¿Cuántas incidencias abiertas hay en Zaragoza?» → el gestor de incidencias.
- «¿Tenemos stock de la zapatilla blanca talla 42?» → el inventario.

El encargo: dar al agente **tools** que lean esos datos en tiempo real, y que el agente **decida
solo** si la pregunta necesita el RAG, una tool o ambos, sin que el usuario lo diga.

Dos cosas que no se pueden pasar por alto:

1. Las tools leen de **los servicios que ya existen** (gestor de incidencias e inventario). Nada de
   datos simulados ni de un dataset paralelo.
2. Si una tool falla o el servicio no responde, el grafo necesita una **ruta explícita de
   recuperación**, no un error que rompa la corrida.

Y además: contrato tipado de entrada y salida, **solo lectura**, **timeout numérico**, fallback
honesto («no pude confirmar el estado de ese ticket ahora mismo»), **una tool = una cosa**, un trace
que muestre RAG / tool / ambos y en qué orden, y al menos 2 evals de enrutamiento.

---

## 2. Por qué una tool y no meter los tickets en el RAG

Era tentador indexar las incidencias en Qdrant, como los documentos de política. El tech lead lo
descartó, y la razón es importante:

| | Copia indexada en el vector store | Tool que lee el servicio |
|---|---|---|
| Frescura | Desactualizada en cuanto alguien cambia un estado | Siempre el dato actual |
| Qué responde bien | «Algo parecido a…» (similitud) | «Exactamente este ticket», «exactamente cuántas» |
| Mantenimiento | Reindexar en cada cambio (o a intervalos) | Ninguno |
| Riesgo | Responder con seguridad un estado viejo | Que el servicio no responda → fallback |

Regla práctica: **el RAG es para conocimiento que cambia poco y se busca por significado** (una
política). **Una tool es para datos que cambian y se buscan por clave o filtro** (un ticket, un
stock). El RAG del hito 24 **no se ha tocado**.

---

## 3. Las decisiones que se tomaron (y quién las tomó)

Antes de escribir código se plantearon las decisiones con alternativas y se eligieron contigo:

| Decisión | Elegido | Alternativas descartadas |
|---|---|---|
| Cómo leen las tools | **En proceso**, a través de la capa de servicio (por mantenimiento: si cambia el servicio, cambia en un solo sitio) | HTTP con cuenta de servicio |
| Quién enruta | **Un LLM con salida estructurada** (JSON validado con Pydantic) | Reglas con expresiones regulares; híbrido |
| Qué tools | **Tres**: incidencia por id, listado filtrado, stock de producto | — |
| Quién redacta el fallback | **El LLM**, con el fallo explícito en el prompt (mantiene la regla del hito 24) | Un mensaje fijo sin LLM |
| Tool de «incidencias graves» | **No, por ahora** (ver [pendiente](#24-lo-que-queda-pendiente)) | — |

Sobre la última: el gestor de incidencias **no tiene ningún campo de gravedad o prioridad** (solo
`category`, `status`, `origin`, `branch`). Una tool que «clasifique graves» tendría que inventarse
el criterio y presentarlo como dato del servicio, justo lo que la regla (1) prohíbe. Lo correcto es
añadir un campo `priority` al gestor (decisión de Operaciones) y, entonces, un filtro más en
`list_incidents`.

---

## 4. HTTP o en proceso: cómo elegir según la arquitectura

El encargo aceptaba dos formas de que la tool lea el gestor de incidencias:

**(a) Por HTTP**: la tool hace `GET http://…/api/incidents/42` con un cliente como `httpx`, igual
que lo haría el backoffice.

**(b) En proceso**: la tool importa y llama a la función que usa el propio endpoint
(`store.get_incident_by_id(42)`).

La pregunta que decide es: **¿el agente y el servicio se despliegan juntos, en el mismo proceso?**

```text
TrackFlow hoy (monorepo, un solo proceso):

  ┌──────────────────── uvicorn services.api.main:app ─────────────────────┐
  │  /agent/query ──► grafo ──► tool ──► store.get_incident_by_id()  ──► TinyDB
  │  /api/incidents/{id} ─────────────► store.get_incident_by_id()  ──► TinyDB
  │  /inventory/products ─────────────► inventory_service.list_skus() ──► Supabase
  └─────────────────────────────────────────────────────────────────────────┘
```

| Criterio | (a) HTTP | (b) En proceso |
|---|---|---|
| Cuándo encaja | Servicios desplegados por separado (otra máquina, otro equipo, otro lenguaje) | Mismo paquete y mismo proceso: **nuestro caso** |
| Contrato | El público (la respuesta JSON del endpoint) | El de la función; para no ver más que un cliente HTTP, se valida con el mismo `response_model` (`IncidentRead`, `SKURead`) |
| Autenticación | Hace falta: una cuenta de servicio, su contraseña en el `.env`, login y token | No hay frontera HTTP: no hay JWT que validar |
| Timeout | Nativo (`httpx.get(..., timeout=4)`) | Hay que imponerlo: la llamada va en un hilo y se espera como mucho 4 s |
| Solo lectura | Fácil: el cliente solo hace GET | Hay que garantizarlo: solo se importan funciones de lectura y un test lo vigila |
| Coste | Serialización JSON, red local, un hilo más del servidor ocupado | Una llamada a función |
| Si mañana el servicio se separa | No cambia nada | Hay que reescribir los lectores (solo esas 3 funciones pequeñas) |
| Mantenimiento | Dos sitios que mantener en sintonía (endpoint y cliente) | **Uno**: si cambia el servicio, la tool lo usa tal cual |

**Elegimos (b)** porque el gestor de incidencias y el de inventario viven en el mismo paquete del
monorepo y se ejecutan en el mismo proceso que el agente. El precio de (b) se pagó así:

- **Contrato público**: la salida se valida con `IncidentRead` / `SKURead`, los mismos schemas que
  la API usa como `response_model`. La tool no ve ni un campo más que un cliente HTTP.
- **Timeout**: un `ThreadPoolExecutor` y `future.result(timeout=4)` (paso 4).
- **Solo lectura**: un conjunto `READ_ONLY_FUNCTIONS` y un test que lee el código (paso 4).
- **Lectores aislados**: las únicas líneas que tocan los servicios son tres funciones pequeñas
  (`_read_incident`, `_read_all_incidents`, `_read_products`). Si un día el gestor se separa, se
  cambian esas tres por llamadas HTTP y nada más.

> Regla general: **en proceso si se despliegan juntos y quieres un solo punto de mantenimiento;
> HTTP si están (o van a estar pronto) separados, o si la frontera de autenticación importa.**

---

## 5. Conceptos nuevos: tool, enrutador, reducer, fallback

| Concepto | Qué es | En el código |
|---|---|---|
| **Tool** | Una función que el agente puede usar para obtener datos (o actuar) fuera del modelo. Aquí, solo para **leer** | `get_incident`, `list_incidents`, `get_product_stock` |
| **Contrato tipado** | La forma exacta de la entrada y la salida, validada en ejecución. Si la entrada no cumple, la tool no llama al servicio | Modelos Pydantic `GetIncidentInput`, `ToolResult`… |
| **Enrutador** (*router*) | El paso que decide qué fuentes consultar. Aquí lo decide un LLM | Nodo `route_question` → `plan_route()` |
| **Salida estructurada / JSON mode** | Pedir al modelo que responda **solo** con un JSON con una forma dada, en vez de texto libre | `response_format={"type": "json_object"}` |
| **Plan** | El resultado del enrutador: `{use_rag, incident_id, incident_filters, product, reason}` | `RoutePlan` |
| **Reducer** | Cómo se combina lo que devuelve un nodo con lo que ya hay en el estado. Por defecto se **sustituye**; con `operator.add` se **añade** | `tool_results`, `notices` |
| **Timeout** | Tiempo máximo que se espera a un servicio antes de rendirse | `DEFAULT_TOOL_TIMEOUT_SECONDS = 4.0` |
| **Fallback / ruta de recuperación** | Lo que hace el grafo cuando una tool no trae el dato: en vez de romperse, convierte el fallo en un aviso honesto y sigue | Nodo `tool_fallback` |

---

## 6. Mapa del proyecto: qué va en cada archivo

```text
data/pipelines/agent_tools.py    NUEVO  contratos, timeout, las 3 tools (solo lectura, en proceso)
data/pipelines/agent_router.py   NUEVO  RoutePlan, el prompt del enrutador y plan_route()
data/pipelines/agent.py          el grafo: estado nuevo, nodos de tools, tool_fallback, aristas, trace
data/pipelines/rag.py            generate_answer(question, context, *, tools=None): datos y avisos al prompt
services/routers/agent.py        sin cambios de lógica (solo su documentación)
tests/pipelines/test_agent_tools.py   NUEVO  las tools contra la capa de servicio real (19 tests)
tests/pipelines/test_agent_router.py  NUEVO  contrato del enrutador y del prompt (16 tests)
tests/pipelines/test_agent_graph.py   reescrito: estructura, enrutamiento, fallback, trace (20 tests)
tests/pipelines/test_agent_evals.py   reescrito: 8 evals (offline / live)
tests/knowledge/test_agent_endpoint.py  + una tool que falla es un 200 con aviso honesto (15 tests)
.env.example                     AGENT_TOOL_TIMEOUT_SECONDS
```

Los servicios que se leen **no se han modificado**: `services/api/store.py` (incidencias, TinyDB)
y `services/inventory_service.py` (inventario, Supabase).

---

## 7. Paso 1 — Conocer los servicios que vas a leer

Antes de escribir una tool hay que leer el servicio: qué endpoints de lectura tiene, qué funciones
usan, qué devuelven y qué valores admiten.

**Gestor de incidencias** (`services/api/routes/incidents.py`, CONTEXT-8):

| Endpoint | Función que usa | Devuelve |
|---|---|---|
| `GET /api/incidents?status=&branch=&category=&origin=` | `store.get_all_incidents()` + filtro | `list[IncidentListItem]`, más recientes primero |
| `GET /api/incidents/{id}` | `store.get_incident_by_id(id)` | `IncidentRead` o 404 |

Valores válidos (en `packages/shared/incident_model.py`):

- `status`: `open`, `in_progress`, `resolved`, `discarded`.
- `branch`: `central`, `la_warehouse`, `la_office`, `zaragoza_warehouse`, `zaragoza_office`.
- `category`: `lost_parcel`, `delivery_failure`, `inventory_discrepancy`, `carrier_issue`,
  `returns_issue`, `warehouse_incident`, `system_failure`, `client_complaint`, `other`.

Los datos viven en **TinyDB** (`services/api/db.json`), con un candado (`_lock`) porque TinyDB no
es seguro con varios hilos.

**Inventario** (`services/routers/inventory.py`, CONTEXT-9):

| Endpoint | Función que usa | Devuelve |
|---|---|---|
| `GET /inventory/products` | `inventory_service.list_skus(db)` | `list[SKURead]` con `current_stock` y `stock_by_warehouse` (`LA`, `ZGZ`) |

El stock **no se guarda**: se calcula como suma de entradas − suma de salidas. Los datos viven en
**Supabase** (PostgreSQL) y el endpoint tiene **una caché de 5 minutos**. La tool llama directamente
a `list_skus()`, así que **no pasa por esa caché**: siempre el stock actual.

Fíjate en lo que **no** hay: ningún campo de gravedad/prioridad, y ningún endpoint de inventario
para buscar por nombre (por eso la tool filtra el listado, paso 5).

---

## 8. Paso 2 — Diseñar el grafo nuevo en papel

```mermaid
graph TD;
    S([START]) --> receive_question;
    receive_question -. valid .-> route_question;
    receive_question -. failed .-> E([END]);
    route_question -.-> retrieve & get_incident & list_incidents & get_product_stock & generate_answer;
    retrieve -. failed .-> E;
    retrieve -.-> get_incident & list_incidents & get_product_stock & generate_answer;
    get_incident -. recover .-> tool_fallback;
    get_incident -.-> list_incidents & get_product_stock & generate_answer;
    list_incidents -. recover .-> tool_fallback;
    list_incidents -.-> get_product_stock & generate_answer;
    get_product_stock -. recover .-> tool_fallback;
    get_product_stock -.-> generate_answer;
    tool_fallback -.-> list_incidents & get_product_stock & generate_answer;
    generate_answer --> E;
```

(El diagrama exacto lo genera `uv run python -m data.pipelines.agent --check`.)

### Las decisiones de diseño

**1. Un nodo por tool**, más un nodo de enrutamiento y uno de recuperación. Así el trace dice con
nombre propio qué se consultó: `get_incident`, no «call_tools».

**2. Ejecución secuencial con un orden fijo**: `retrieve → get_incident → list_incidents →
get_product_stock → generate_answer`, saltando lo que el plan no pide. Se podían lanzar en paralelo
(LangGraph lo permite con `Send`), pero con datos que tardan milisegundos no compensa la
complejidad, y en secuencia el trace se lee de arriba abajo.

**3. «Qué falta por hacer» se deduce del estado**: si existe `context`, el RAG ya corrió; si en
`tool_results` hay un resultado de `get_incident`, esa tool ya corrió. No hace falta un contador.

**4. Dos tipos de fallo, dos tratamientos**:

| Fallo | Qué pasa | Por qué |
|---|---|---|
| Una **tool** no trae el dato (timeout, servicio caído, no existe) | `tool_fallback` → la corrida **sigue** y responde con un aviso | Regla (2) del encargo: la corrida no se rompe |
| El **enrutador** falla | Plan por defecto (solo RAG), marcado `source: "default"` | Mejor responder con el RAG que no responder |
| El **RAG** falla (Qdrant caído) | `END` con error 503, como en el hito 25 | No cambia el comportamiento previo (ver pendiente) |
| El **LLM de respuesta** falla | Error 502, como en el hito 25 | Sin modelo no hay nadie que redacte |

---

## 9. Paso 3 — Los contratos tipados de las tools

Un **contrato tipado** deja escrito, en código que se valida al ejecutar, qué recibe y qué
devuelve cada tool. Se usan modelos **Pydantic** (la misma librería con la que FastAPI valida los
cuerpos de las peticiones).

### Entrada

```python
class _Input(BaseModel):
    model_config = ConfigDict(extra="forbid")   # un argumento desconocido es un error, no se ignora

class GetIncidentInput(_Input):
    incident_id: int = Field(ge=1)

class ListIncidentsInput(_Input):
    status: Status | None = None
    branches: list[Branch] = Field(default_factory=list)   # OR: Zaragoza = las dos sedes de Zaragoza
    category: Category | None = None

class ProductStockInput(_Input):
    product: str = Field(min_length=2, max_length=100)
```

`Status`, `Branch` y `Category` son los mismos `Literal` que usa la API
(`services/api/incident_models.py`): un estado `"abierta"` o una sede `"zaragoza"` no pasan.

**¿Por qué `branches` es una lista?** «¿Cuántas incidencias abiertas hay en Zaragoza?» abarca dos
sedes (`zaragoza_warehouse` y `zaragoza_office`). Con un solo valor habría que llamar dos veces o
contestar mal. Sigue siendo **una sola cosa** (listar incidencias filtradas).

### Salida: siempre un `ToolResult`

```python
ToolStatus = Literal["ok", "not_found", "unavailable", "invalid_input"]

class ToolResult(BaseModel):
    tool: str
    input: dict[str, Any]
    status: ToolStatus
    output: dict[str, Any] | None = None   # solo con status="ok"
    exception: str | None = None           # solo el TIPO de excepción, nunca su texto
    duration_ms: float
```

**Una tool nunca lanza excepciones**: devuelve un `ToolResult` con su `status`. Eso es lo que
permite que el grafo decida con una arista (ok → seguir, otra cosa → recuperar) en vez de reventar.

| `status` | Significado |
|---|---|
| `ok` | El servicio respondió y hay datos en `output` |
| `not_found` | El servicio respondió, pero lo buscado no existe (ticket o producto) |
| `unavailable` | El servicio no respondió a tiempo o falló (`exception` dice el tipo: `TimeoutError`, `ConnectionError`…) |
| `invalid_input` | Los argumentos no cumplen el contrato: **no se llamó** al servicio |

Y el `output` de `ok` también tiene contrato: `IncidentRead` (get_incident), `IncidentListOutput`
(`total`, `by_status`, hasta 10 `IncidentBrief` sin la descripción) y `ProductStockOutput`
(`matches`, hasta 5 `ProductStock`).

---

## 10. Paso 4 — Timeout y solo lectura

### El timeout: 4 segundos, explícito

```python
DEFAULT_TOOL_TIMEOUT_SECONDS = 4.0          # o AGENT_TOOL_TIMEOUT_SECONDS en .env
_EXECUTOR = ThreadPoolExecutor(max_workers=8, thread_name_prefix="agent-tool")

future = _EXECUTOR.submit(call, params)
try:
    output = future.result(timeout=seconds)
except FutureTimeout:
    return result("unavailable", ..., exception="TimeoutError")
```

Una llamada en proceso no tiene timeout propio (`store.get_incident_by_id` no acepta uno). La
técnica: ejecutarla en **otro hilo** (un `ThreadPoolExecutor` es un grupo de hilos reutilizables)
y esperar el resultado **como mucho 4 s**. Si no llega, la tool devuelve `unavailable` y el grafo
sigue.

Lo que hay que saber: **Python no puede matar un hilo**. El hilo atascado sigue hasta que el
servicio le responda; simplemente nadie lo espera. Por eso el grupo es compartido y limitado (8):
si un servicio se cuelga, como mucho ocupa 8 hilos, y las corridas siguientes siguen respondiendo
«no disponible» a los 4 s.

¿Por qué 4 s? Una respuesta del agente ya tarda ~2-3 s (enrutador + generación). Leer TinyDB tarda
milisegundos y una consulta a Supabase, decenas. 4 s es mucho margen para lo normal y corta antes
de que el usuario piense que la página se ha colgado.

### Solo lectura: una lista blanca y un test que la vigila

```python
READ_ONLY_FUNCTIONS = {"get_incident_by_id", "get_all_incidents", "list_skus"}
```

El test `test_the_tools_only_use_read_functions_of_the_services` **lee el código fuente** del
módulo con `ast` (el analizador de Python), busca cada `store.<algo>` e `inventory_service.<algo>`
y comprueba que el conjunto es exactamente ese. Si alguien escribe `store.update_incident(...)` en
una tool, el test falla. Además, `test_running_every_tool_leaves_the_data_unchanged` ejecuta las
tres tools y comprueba que incidencias y stock quedan idénticos.

---

## 11. Paso 5 — Las tres tools

Las tres siguen el mismo esquema: **validar la entrada → llamar al servicio con timeout →
clasificar el resultado**, que vive en una función común (`_run`). Cada tool solo aporta su
llamada:

```python
def get_incident(args, *, read_incident=None, timeout=None) -> ToolResult:
    def call(params: GetIncidentInput) -> IncidentRead:
        incident = (read_incident or _read_incident)(params.incident_id)
        if incident is None:
            raise _NotFound()
        return IncidentRead.model_validate(incident)      # el mismo contrato que GET /api/incidents/{id}
    return _run(GET_INCIDENT, GetIncidentInput, args, call, timeout)
```

| Tool | Lee con | Hace |
|---|---|---|
| `get_incident` | `store.get_incident_by_id` | Devuelve la incidencia validada con `IncidentRead`; `not_found` si no existe |
| `list_incidents` | `store.get_all_incidents` | Filtra igual que `GET /api/incidents` (y con varias sedes), ordena por fecha descendente, devuelve el total, el reparto por estado y las 10 más recientes. 0 resultados es una respuesta válida (`ok`, total 0) |
| `get_product_stock` | `inventory_service.list_skus` | Busca los productos cuyo nombre o SKU contiene **todas** las palabras (sin mayúsculas ni tildes: «camiseta algodon» encuentra «Camiseta algodón»); `not_found` si ninguno |

### Los lectores por defecto se importan al usarse

```python
def _read_incident(incident_id):
    from services.api import store   # abre TinyDB: solo cuando de verdad se consulta
    return store.get_incident_by_id(incident_id)
```

Importar `services.api.store` **abre el archivo TinyDB**, e importar `services.database` crea el
motor de Supabase. Si se importaran arriba del módulo, `python -m data.pipelines.agent --check`
(que corre en `docker build`) abriría bases de datos solo para compilar el grafo. Importándolos
dentro de la función, solo se abren cuando una tool se ejecuta de verdad.

### Inyección para los tests

`read_incident=`, `read_all=`, `read_products=` y `timeout=` permiten sustituir el lector en un test
(por ejemplo, uno que tarde 2 s para probar el timeout). En producción se usan los reales.

---

## 12. Paso 6 — El enrutador: un LLM que devuelve JSON

### El plan

```python
class RoutePlan(BaseModel):
    use_rag: bool = False
    incident_id: int | None = Field(None, ge=1)
    incident_filters: IncidentFilters | None = None   # status, branches, category
    product: str | None = Field(None, min_length=2, max_length=100)
    reason: str = ""
```

Cada campo activa una fuente. Pueden activarse varios a la vez («ambos»). Si el modelo no activa
ninguno (un saludo, una pregunta rara), un validador pone `use_rag=True`: el modelo de respuesta
dirá con honestidad si no hay información.

### La llamada

```python
completion = llm.chat.completions.create(
    model=settings.generation_model,
    messages=[{"role": "system", "content": ROUTER_PROMPT}, {"role": "user", "content": question}],
    temperature=0,                               # la misma pregunta, la misma ruta
    response_format={"type": "json_object"},     # JSON mode: solo puede devolver JSON
)
plan = parse_plan(completion.choices[0].message.content)   # Pydantic valida
```

- **JSON mode**: se comprobó antes con el modelo de 4Geeks que lo admite (devolvió
  `{"use_rag":true,"incident_id":42}` con y sin la opción). Con él, el modelo no puede contestar
  con texto libre.
- **`temperature=0`**: el enrutamiento debe ser repetible.
- **`parse_plan()`** valida con Pydantic: un `incident_id` de 0, un estado `"abierta"` o un JSON
  roto lanzan `RouterError`. **Nunca** se ejecuta una tool con argumentos que no cumplen el contrato.

### El prompt del enrutador (lo esencial)

1. Describe cada fuente y **cuándo** usarla: el RAG para lo **estándar**, las tools para datos que
   **cambian**.
2. Lista los **valores exactos** que aceptan los filtros (los mismos `STATUSES`, `BRANCHES`,
   `CATEGORIES` del gestor, insertados desde el código para que no se desincronicen) y cómo
   traducir: «abierta = open», «Zaragoza = las dos sedes de Zaragoza».
3. Reglas: estado de incidencias o stock **siempre con la tool, nunca con el RAG**; RAG solo si
   además hace falta una política.
4. Cinco ejemplos (*few-shot*): uno por tipo de ruta.

### ¿Por qué un LLM y no reglas?

Con expresiones regulares («incidencia (\d+)», «stock de (.+)») «¿cómo va el ticket 42?», «¿nos
quedan zapatillas blancas de la 42?» o «¿cuántos problemas abiertos tiene el almacén de Zaragoza?»
se escaparían. El LLM entiende paráfrasis y extrae los argumentos. El precio: **una llamada más al
modelo por pregunta** (~1,2 s y su coste) y que el enrutamiento no es 100 % determinista; por eso
se mide con evals en modo live.

---

## 13. Paso 7 — Los datos de las tools en el prompt

`generate_answer(question, context)` sigue existiendo con la misma firma; se le añadió un argumento
**opcional**:

```python
def generate_answer(question, context, *, tools=None, llm=None) -> str
```

- **Sin `tools`** el prompt es **exactamente** el del hito 24 (lo comprueba un test): `/knowledge/query`
  no cambia.
- **`context=None`** significa «no se consultó la base de conocimiento» (distinto de `[]`, «se
  consultó y no había nada»). El prompt lo dice: `(no consultado: … no apliques la regla 3 …)`. Sin
  esto, la regla 3 del hito 24 («si el contexto no contiene la respuesta, di que no tienes la
  información») haría que el modelo contestara «No tengo esa información» a «¿en qué estado está la
  42?» aunque la tool sí trajo el dato.
- **Con `tools`** se añade al mensaje una sección `DATOS EN TIEMPO REAL` (el `output` de cada tool
  en JSON, tal cual) y, si los hay, los `AVISOS`. Y al prompt de sistema, tres reglas:

> 7. Los datos en tiempo real son la única fuente válida para el estado de una incidencia o el stock;
> copia ids, estados y cantidades tal cual; traduce `open` = abierta, `in_progress` = en curso…
> 8. Si hay AVISOS, inclúyelos con el mismo sentido. **Nunca supongas el estado de una incidencia ni
> el stock de un producto que no aparezca en los datos.**
> 9. En «Fuente: …» añade «Gestor de incidencias» o «Inventario».

Cuando una tool falla, a `generate_answer` le llegan **cero datos de esa tool** y un aviso. No hay
nada de lo que inventar un estado.

---

## 14. Paso 8 — El estado nuevo y los reducers

```python
class AgentState(TypedDict, total=False):
    question: str
    plan: dict[str, Any]                                          # NUEVO: la decisión del enrutador
    context: list[dict[str, Any]]
    tool_results: Annotated[list[dict[str, Any]], operator.add]   # NUEVO: un ToolResult por tool
    notices: Annotated[list[str], operator.add]                   # NUEVO: avisos de tool_fallback
    answer: str
    error: AgentError
```

Siguen sin estar el historial ni los mensajes. Las tres claves nuevas pasan la prueba del hito 25
(«¿quién la escribe y quién la lee?»):

| Clave | La escribe | La lee | Para |
|---|---|---|---|
| `plan` | `route_question` | `next_step()`, los nodos de tools, `generate_answer` | Decidir el siguiente paso y los argumentos de cada tool |
| `tool_results` | cada tool | `route_after_tool()`, `tool_fallback`, `generate_answer` | Saber si recuperar y pasar los datos al modelo |
| `notices` | `tool_fallback` | `generate_answer` | Que el modelo diga lo que no pudo confirmar |

### Qué es `Annotated[list, operator.add]`

Por defecto, cuando un nodo devuelve `{"tool_results": [r2]}`, LangGraph **sustituye** el valor
anterior. Con dos tools, el resultado de la segunda **borraría** el de la primera. `Annotated[...,
operator.add]` le dice a LangGraph que use un **reducer** distinto: `valor_viejo + valor_nuevo`
(concatenar listas). Por eso cada tool devuelve una lista de **un** elemento y el estado acumula.

Efecto visible: las claves con reducer existen desde el principio como listas vacías (en el primer
checkpoint ya aparecen `"tool_results": [], "notices": []`).

---

## 15. Paso 9 — Nodos y aristas condicionales

### Los nodos nuevos

```python
def route_question(state):          # sin decorador de errores: su fallo se RECUPERA
    try:
        plan = (router_fn or agent_router.plan_route)(state["question"])
        return {"plan": {**plan.model_dump(mode="json"), "source": "llm"}}
    except Exception as error:
        default = RoutePlan(use_rag=True, reason="plan por defecto: el enrutador falló")
        return {"plan": {**default.model_dump(mode="json"), "source": "default",
                         "router_exception": type(error).__name__}}

def tool_node(name):                # uno por tool: get_incident, list_incidents, get_product_stock
    def node(state):
        result = tools[name](TOOL_ARGS[name](state["plan"]))
        return {"tool_results": [result.model_dump(mode="json")]}
    return node

def tool_fallback(state):
    return {"notices": [fallback_notice(state["tool_results"][-1])]}
```

`TOOL_ARGS` saca de `plan` los argumentos de cada tool (`{"incident_id": plan["incident_id"]}`…).

### Las funciones de ruta

```python
def next_step(state):
    """El siguiente paso del plan que aún no se ha hecho. Orden fijo: RAG, tools, generar."""
    plan = state.get("plan") or {}
    done = {result["tool"] for result in state.get("tool_results", [])}
    if plan.get("use_rag") and "context" not in state:               return RETRIEVE
    if plan.get("incident_id") and GET_INCIDENT not in done:          return GET_INCIDENT
    if plan.get("incident_filters") is not None and LIST_INCIDENTS not in done: return LIST_INCIDENTS
    if plan.get("product") and GET_PRODUCT_STOCK not in done:         return GET_PRODUCT_STOCK
    return GENERATE_ANSWER

def route_after_tool(state):
    """La última tool trajo datos → sigue el plan. No los trajo → recuperar."""
    return "recover" if state["tool_results"][-1]["status"] != "ok" else next_step(state)
```

Esta es la **condición real** que pide el encargo: el camino depende de lo que decidió el
enrutador y de lo que devolvió cada tool, no de una secuencia escrita a mano.

### Los `path_map`: solo los caminos posibles

```python
STEP_ORDER = (RETRIEVE, GET_INCIDENT, LIST_INCIDENTS, GET_PRODUCT_STOCK, GENERATE_ANSWER)

def steps_after(node):   # path_map con los pasos posteriores a `node`
    later = STEP_ORDER if node is None else STEP_ORDER[STEP_ORDER.index(node) + 1:]
    return {step: step for step in later}

graph.add_conditional_edges(ROUTE_QUESTION, next_step, steps_after(None))
graph.add_conditional_edges(RETRIEVE, route_after_retrieve, {**steps_after(RETRIEVE), "failed": END})
for name in TOOLS:
    graph.add_conditional_edges(name, route_after_tool, {**steps_after(name), "recover": TOOL_FALLBACK})
graph.add_conditional_edges(TOOL_FALLBACK, next_step, steps_after(GET_INCIDENT))
```

Como `next_step()` nunca vuelve atrás, cada nodo solo puede ir a los pasos que tiene **detrás**. Así
`compile()` valida exactamente esos destinos y el diagrama no dibuja caminos imposibles (ver
[sorpresa 2](#22-errores-y-sorpresas-por-el-camino)).

---

## 16. Paso 10 — La ruta de recuperación

Cuando una tool devuelve algo distinto de `ok`, la arista `recover` lleva a `tool_fallback`, que
traduce el fallo a un **aviso honesto** y deja que el plan continúe:

| Tool | `status` | Aviso |
|---|---|---|
| `get_incident` | `not_found` | «No existe ninguna incidencia con el id 99 en el gestor de incidencias.» |
| `get_incident` | `unavailable` / `invalid_input` | «No pude confirmar el estado de la incidencia 42 ahora mismo: el gestor de incidencias no respondió.» |
| `list_incidents` | cualquiera | «No pude consultar las incidencias ahora mismo: el gestor de incidencias no respondió.» |
| `get_product_stock` | `not_found` | «No encuentro ningún producto que coincida con «patinete» en el inventario.» |
| `get_product_stock` | `unavailable` | «No pude confirmar el stock de «zapatilla» ahora mismo: el inventario no respondió.» |

Después, `next_step()` sigue con lo que quede del plan (otra tool, o generar). Si la pregunta pedía
la incidencia 99 **y** el stock de zapatillas, el trace es:

```text
get_incident (not_found) → tool_fallback → get_product_stock → … → generate_answer
```

Garantías contra inventar un estado:

1. A `generate_answer` solo llegan los resultados con `status == "ok"`: de la tool fallida, **cero datos**.
2. El aviso va en una sección `AVISOS (inclúyelos en la respuesta)`.
3. La regla 8 del prompt prohíbe suponer estados o stock que no estén en los datos.
4. La respuesta sigue siendo un **200**: la corrida terminó bien, con una respuesta honesta.

Respuesta real con el gestor «caído» (modelo `gpt-6-luna`, 16/12/2026):

> No pude confirmar el estado de la incidencia 1 ahora mismo: el gestor de incidencias no
> respondió. No tengo el estado confirmado.

---

## 17. Paso 11 — El trace: qué fuente, en qué orden

El trace del hito 25 gana tres campos y los resúmenes de las tools:

| Campo | Qué dice |
|---|---|
| `route` | La decisión del enrutador: `use_rag`, `incident_id`, `incident_filters`, `product`, `reason` y `source` (`llm`, o `default` si el enrutador falló, con `router_exception`) |
| `sources` | Las fuentes **consultadas**, **en orden**: `["retrieve"]`, `["get_incident"]`, `["retrieve", "get_incident"]`… **Lo primero que hay que mirar** |
| `notices` | Los avisos de la ruta de recuperación (vacío si todo fue bien) |

Cada paso de una tool muestra `{tool, input, status, exception, duration_ms, result}`, con un
`result` resumido: el estado de la incidencia (sin la descripción), el total y los ids del listado,
el stock por almacén. Nunca textos largos.

### Un trace real: «ambos» (16/12/2026)

Pregunta: *«La incidencia 1 es una devolución internacional: ¿en qué estado está y quién debe
gestionarla según nuestra política?»*

```json
{
  "status": "completed",
  "route": {"use_rag": true, "incident_id": 1, "incident_filters": null, "product": null,
            "reason": "estado del ticket y política de devoluciones internacionales", "source": "llm"},
  "sources": ["retrieve", "get_incident"],
  "notices": [],
  "nodes": ["receive_question", "route_question", "retrieve", "get_incident", "generate_answer"],
  "steps": [
    {"step": 2, "node": "route_question", "duration_ms": 1289.8, "output": {"plan": "…(el mismo que route)…"}},
    {"step": 3, "node": "retrieve", "duration_ms": 515.9, "output": {"context": [
      {"source_document": "returns-policy", "chunk_index": 3,
       "section": "Política de Devoluciones > Las devoluciones internacionales (compradas en un país, devueltas en…",
       "score": 0.592}, "…"]}},
    {"step": 4, "node": "get_incident", "duration_ms": 1.1, "output": {"tool_results": [
      {"tool": "get_incident", "input": {"incident_id": 1}, "status": "ok", "exception": null,
       "duration_ms": 0.2,
       "result": {"id": 1, "status": "in_progress", "category": "returns_issue",
                  "branch": "zaragoza_warehouse", "updated_at": "2026-12-14T16:30:00+00:00"}}]}},
    {"step": 5, "node": "generate_answer", "duration_ms": 1329.4, "output": {"answer": "…"}}
  ]
}
```

Respuesta:

> La incidencia 1 está **en curso**. Según nuestra política, las devoluciones internacionales
> requieren gestión manual del equipo de **Sofía Ramos, Gerente de Devoluciones**.
>
> Fuente: Política de Devoluciones; Gestor de incidencias

Se ve todo: el enrutador eligió **ambas** fuentes, el RAG encontró el chunk exacto de devoluciones
internacionales (0,592), la tool leyó el estado actual en 0,2 ms, y la respuesta cita las dos
fuentes. También se ve el **coste** del enrutador: ~1,3 s, tanto como la generación.

Otras corridas reales del mismo día:

| Pregunta | `sources` | Respuesta |
|---|---|---|
| ¿En qué estado está la incidencia 1? | `["get_incident"]` | «La incidencia 1 está en curso. Fuente: Gestor de incidencias» |
| ¿Tenemos stock de la zapatilla blanca talla 42? | `["get_product_stock"]` | «Sí. Hay 120 unidades de la zapatilla blanca talla 42 en Los Ángeles. En Zaragoza hay 0. Fuente: Inventario» |
| ¿Cuántas incidencias abiertas hay en Zaragoza? | `["list_incidents"]` con `branches: [zaragoza_warehouse, zaragoza_office]` | «Hay 0 incidencias abiertas en Zaragoza. Fuente: Gestor de incidencias» |

---

## 18. Paso 12 — Tests y evals

| Archivo | Qué prueba | Qué es real |
|---|---|---|
| `tests/pipelines/test_agent_tools.py` (19) | Las tools: contrato, datos actuales, `not_found`, `invalid_input`, filtros, timeout, fallo, **solo lectura** | La capa de servicio: `store` sobre el TinyDB de pruebas, `inventory_service` sobre SQLite |
| `tests/pipelines/test_agent_router.py` (16) | El enrutador: JSON mode, `temperature=0`, validación del plan, fallos; el prompt con y sin tools | Nada (LLM doble) |
| `tests/pipelines/test_agent_graph.py` (20) | El grafo: nodos, aristas de recuperación, reducers, enrutamiento RAG / tool / ambos, fallback, router caído, checkpoints, trace | Las tools reales con lectores inyectados |
| `tests/pipelines/test_agent_evals.py` (8) | Los **evals** | Ver tabla de abajo |
| `tests/knowledge/test_agent_endpoint.py` (15) | HTTP: + una tool que falla es un 200 con aviso, sin filtrar la excepción | El grafo con dobles |

### Los evals

| Eval | Pregunta | Criterio verificable |
|---|---|---|
| `politica_devoluciones_por_rag` | ¿Cuál es la ventana de devolución estándar? | `sources == ["retrieve"]` (**RAG, no tool**); `returns-policy` recuperado; «30 días» en el prompt / la respuesta |
| `transportista_aragon_por_rag` | ¿Qué transportista tiene mejor cobertura en las zonas rurales de Aragón? | `sources == ["retrieve"]`; `carrier-coverage`; «SEUR» |
| `estado_incidencia_por_tool` | ¿En qué estado está la incidencia N? | `sources == ["get_incident"]` (**tool, no RAG**); el contexto dice «no consultado»; `in_progress` en el prompt; «en curso» en la respuesta |
| `stock_producto_por_tool` | ¿Tenemos stock de la zapatilla blanca talla 42? | `sources == ["get_product_stock"]`; «120» |
| `incidencia_y_politica_ambos` | La incidencia N es una devolución internacional: ¿estado y quién la gestiona? | `sources == ["retrieve", "get_incident"]` (**ambos, en ese orden**); «Sofía Ramos» y «en curso» |
| `fallback_incidencias_caido` | ¿En qué estado está la incidencia N? (gestor caído) | Pasa por `tool_fallback`; `status: completed`; avisos en el trace; «no pude confirmar» en la respuesta; la excepción no aparece |
| `out_of_domain…` | ¿Cuál es la capital de Francia? | RAG con 0 chunks; «No tengo esa información» |
| `empty_question…` | `"   "` | Corta en `receive_question`; 0 llamadas al LLM |

Los datos de los evals se crean **con los propios servicios** (`store.create_incident`,
`inventory_service.create_sku` + `register_entry`), igual que los crearía la aplicación: las tools
los leen por su camino normal.

### Offline y live: qué mide cada uno

```bash
uv run python -m pytest tests/pipelines/test_agent_evals.py -v                       # offline
AGENT_EVALS_LIVE=1 uv run python -m pytest tests/pipelines/test_agent_evals.py -v    # live
```

En PowerShell: `$env:AGENT_EVALS_LIVE=1; uv run python -m pytest tests/pipelines/test_agent_evals.py -v`.

| | offline | live |
|---|---|---|
| Enrutador | **el plan esperado, fijo** | **el LLM decide** |
| LLM de respuesta | doble que guarda el prompt | el modelo real |
| Demuestra | Que con esa ruta se ejecutan esos nodos y el dato llega al prompt | Además: que el modelo **elige** la fuente correcta sin que la pregunta la nombre, y que la respuesta contiene el dato |

Sé consciente de esto: **los evals de enrutamiento solo miden el enrutamiento en modo live.**
Offline la ruta viene dada, así que lo que se comprueba es la tubería. Hay que lanzar el modo live
cada vez que cambies el prompt del enrutador o el modelo.

---

## 19. Cómo probarlo tú

Igual que en el hito 25 (Qdrant arriba e indexado, la API arrancada, un usuario con sesión). Lo
nuevo:

```powershell
# 1. Compilar y ver el grafo nuevo
uv run python -m data.pipelines.agent --check

# 2. Todos los tests del agente
uv run python -m pytest tests/pipelines/test_agent_tools.py tests/pipelines/test_agent_router.py tests/pipelines/test_agent_graph.py tests/pipelines/test_agent_evals.py tests/knowledge -v

# 3. Los evals con el modelo real
$env:AGENT_EVALS_LIVE=1; uv run python -m pytest tests/pipelines/test_agent_evals.py -v; Remove-Item Env:AGENT_EVALS_LIVE
```

Con la API arrancada y la función `Invoke-Agente` del hito 25, mira `trace.route` y
`trace.sources` en cada respuesta. Preguntas para probar (usa ids y productos que existan en tu
`db.json` y en tu Supabase: `GET /api/incidents` y `GET /inventory/products` te los dan):

| Pregunta | `sources` esperado |
|---|---|
| ¿En qué estado está la incidencia 12? / ¿Cómo va el ticket 12? | `get_incident` |
| ¿Cuántas incidencias abiertas hay en Zaragoza? | `list_incidents` |
| ¿Qué incidencias de paquetes perdidos siguen en curso? | `list_incidents` (`category: lost_parcel`, `status: in_progress`) |
| ¿Nos quedan camisetas azules talla M? | `get_product_stock` |
| ¿Cuál es la ventana de devolución estándar? | `retrieve` |
| La incidencia 12 es de un paquete perdido, ¿qué SLA aplicaba? | `retrieve`, `get_incident` |
| ¿Estado de la incidencia 99999? | `get_incident` → `tool_fallback` («No existe ninguna incidencia…») |

Para ver el **timeout** en acción, pon `AGENT_TOOL_TIMEOUT_SECONDS=0.000001` en `.env`, reinicia la
API y pregunta por una incidencia: el trace mostrará `status: unavailable`, `exception:
TimeoutError`, `tool_fallback` y una respuesta honesta. (Vuelve a dejarlo vacío después.)

---

## 20. Cómo interpretar las respuestas

**Mira primero `route` (qué decidió) y `sources` (qué consultó).**

| Lo que ves | Qué pasó | Qué revisar |
|---|---|---|
| `route.source: "llm"`, `sources` coherente con la pregunta | Camino normal | La respuesta frente a los `result` de las tools |
| `sources` equivocado (p. ej. `retrieve` para «¿cómo va el ticket 12?») | **El enrutador se equivocó** | El prompt del enrutador (añadir un ejemplo parecido) y un eval nuevo |
| `route.source: "default"` + `router_exception` | El enrutador falló (LLM caído, JSON inválido): se usó solo el RAG | Logs `agent_router_failed`; la clave y el modelo |
| Una tool con `status: ok` pero respuesta mala | El dato llegó: es un problema de **generación** | El prompt de generación (reglas 7-9) |
| `tool_fallback` en `nodes`, `notices` con texto | Una tool no trajo el dato y la corrida se recuperó | `exception` de la tool: `TimeoutError` (lento), `ConnectionError`/otro (caído), o `not_found` (no existe) |
| `status: invalid_input` en una tool | El enrutador extrajo mal un argumento y la tool **no** llamó al servicio | El prompt del enrutador |
| HTTP 503 con `failed_node: retrieve` | La base de conocimiento falló (como en el hito 25) | Qdrant |
| HTTP 502 | El LLM de respuesta falló | Clave, red, cuota |

---

## 21. Cómo se comprobó

- `uv run python -m pytest tests -q`: **1333 passed** con todo el proyecto.
- `AGENT_EVALS_LIVE=1 … test_agent_evals.py`: **8/8** a la primera contra 4Geeks: el enrutador eligió
  `retrieve` / `get_incident` / `get_product_stock` / ambos correctamente en todos los casos.
- `--check`: compila; el diagrama solo muestra caminos posibles.
- Corridas reales revisadas a mano (sección 17), con el gestor de incidencias «caído» incluido.

---

## 22. Errores y sorpresas por el camino

**1. `RoutePlan(incident_id=-1)` hacía fallar el módulo de evals entero.** Para los casos que
necesitan «el id de la incidencia que crea el fixture» se usó -1 como marcador, pero el contrato
dice `ge=1` y Pydantic lo rechazó **al importar el archivo**. Solución: guardar el plan del caso
como diccionario con un marcador (`INCIDENT = object()`) y construir el `RoutePlan` dentro del
test. Lección: un contrato bien hecho también te protege de tus propios tests.

**2. El diagrama dibujaba caminos imposibles** (`get_incident → get_incident`,
`get_product_stock → get_incident`). Todas las tools compartían el mismo `path_map` con todos los
destinos. No rompía nada (`next_step()` nunca vuelve atrás) pero el diagrama mentía y `compile()`
validaba destinos que no existen en la práctica. Solución: `steps_after(node)`.

**3. El primer checkpoint ya traía `"tool_results": [], "notices": []`.** Un test del hito 25
esperaba `{"question": …}` a secas. No es un error: las claves con reducer se inicializan vacías.

**4. El enrutador, sin reglas explícitas, mezclaba el RAG en preguntas de tickets.** En la prueba
previa del JSON mode, para «¿En qué estado está la incidencia 42?» el modelo devolvió
`"use_rag": true`. De ahí la regla 1 del prompt («estado o stock: siempre con la tool, nunca con
use_rag») y los ejemplos. Con ellas, los evals live pasan con `sources == ["get_incident"]`.

**5. Ojo con los ejemplos del prompt**: algunos coinciden casi palabra por palabra con preguntas de
los evals («¿Cuántas incidencias abiertas hay en Zaragoza?»). Eso hace esos casos más fáciles de lo
que serían con una paráfrasis. Ver ejercicio 2.

---

## 23. Notas para el PR (autenticación)

> **Las tools no se autentican: leen en proceso.** El gestor de incidencias y el de inventario
> exigen JWT en sus endpoints HTTP, pero las tools no pasan por HTTP: llaman a la capa de servicio
> (`store.get_incident_by_id`, `store.get_all_incidents`, `inventory_service.list_skus`) dentro del
> mismo proceso de la API. No hay token que pasar ni credenciales en el `.env`. El control de
> acceso está antes, en `POST /agent/query`, que exige JWT. El revisor no debe esperar una cuenta de
> servicio.

---

## 24. Lo que queda pendiente

- **Gravedad de incidencias.** El gestor no tiene campo de gravedad/prioridad. Propuesta: tarea en
  el gestor (Operaciones) para añadir `priority` con sus valores y quién la fija; después, `priority`
  como filtro más de `list_incidents`. **No** una tool que clasifique con un criterio inventado.
- **Un RAG caído sigue terminando la corrida con 503**, aunque una tool tuviera el dato. Podría
  tratarse como las tools (aviso y seguir). Se dejó igual para no cambiar el comportamiento del
  hito 25 sin decidirlo.
- **El enrutador cuesta una llamada al LLM por pregunta** (~1,2 s). Si molesta: un atajo
  determinista para lo obvio («incidencia 42») antes del LLM (el enfoque híbrido descartado).
- **Las tools leen del mismo proceso.** Si el gestor de incidencias o el inventario se separan en
  otro servicio, hay que cambiar los tres lectores por llamadas HTTP con cuenta de servicio (la
  sección 4 dice cómo).
- **Hilos atascados**: si Supabase se cuelga de verdad, cada pregunta de stock deja un hilo
  esperando hasta que la conexión caiga. Complemento: un `statement_timeout` en la conexión de
  Postgres.
- **Búsqueda de productos por palabras**: «zapas blancas» no encuentra «Zapatilla blanca». Un
  `not_found` honesto, pero mejorable (sinónimos, o pedir al enrutador el nombre normalizado).
- Pendientes del hito 25 que siguen: el backoffice usa `/knowledge/query`, los checkpoints crecen
  sin límite, SQLite de una sola máquina.

---

## 25. Archivos creados y modificados

| Archivo | Cambio |
|---|---|
| `data/pipelines/agent_tools.py` | **Nuevo.** Contratos, `_run()` con timeout, las 3 tools, `READ_ONLY_FUNCTIONS` |
| `data/pipelines/agent_router.py` | **Nuevo.** `RoutePlan`, `ROUTER_PROMPT`, `parse_plan()`, `plan_route()` |
| `data/pipelines/agent.py` | Estado con `plan`, `tool_results`, `notices`; nodos `route_question`, tools y `tool_fallback`; `next_step`, `route_after_tool`, `steps_after`; trace con `route`, `sources`, `notices` |
| `data/pipelines/rag.py` | `generate_answer(..., tools=None)`, `NOT_CONSULTED_CONTEXT`, `TOOLS_PROMPT`, `format_tools()` |
| `services/routers/agent.py` | Solo documentación (una tool caída es un 200) |
| `tests/pipelines/test_agent_tools.py` | **Nuevo.** 19 tests |
| `tests/pipelines/test_agent_router.py` | **Nuevo.** 16 tests |
| `tests/pipelines/test_agent_graph.py` | Reescrito. 20 tests |
| `tests/pipelines/test_agent_evals.py` | Reescrito. 8 evals |
| `tests/knowledge/test_agent_endpoint.py` | Adaptado + 1 test. 15 tests |
| `.env.example` | `AGENT_TOOL_TIMEOUT_SECONDS` |

---

## 26. Checklist del encargo

- [x] Rama propia (`feature/agent-tools`).
- [x] Contrato tipado de entrada y salida (Pydantic) para cada tool.
- [x] La tool de incidencias lee del gestor existente (`get_incident_by_id`, `get_all_incidents`), sin datos simulados; forma (b), en proceso, explicada y justificada.
- [x] Autenticación: no aplica (en proceso), anotado para el PR.
- [x] Solo lectura: lista blanca + test sobre el código + test de datos sin cambios.
- [x] Un nodo por tool y aristas condicionales que deciden RAG, tool o ambos.
- [x] Timeout explícito y numérico: 4 s (`AGENT_TOOL_TIMEOUT_SECONDS`); el grafo no se queda colgado (test con un lector de 2 s y timeout de 0,2 s).
- [x] Fallback: timeout, fallo o ticket inexistente → `tool_fallback` → respuesta honesta, sin estado inventado.
- [x] Tool de inventario (`get_product_stock`) con el mismo contrato, timeout y fallback.
- [x] El agente decide la fuente sin que el usuario la nombre (enrutador LLM con JSON validado).
- [x] Cada tool hace una sola cosa (3 tools separadas).
- [x] Trace con `route` y `sources` (RAG / tool / ambos, en orden).
- [x] Evals de enrutamiento: tool-no-RAG (`estado_incidencia_por_tool`, `stock_producto_por_tool`), RAG-no-tool (`politica_devoluciones_por_rag`, `transportista_aragon_por_rag`), ambos, y fallback con el gestor caído.
- [ ] Gravedad de incidencias: pendiente, por decisión (sección 24).

---

## 27. Lecciones clave

1. **RAG para lo que cambia poco y se busca por significado; tools para lo que cambia y se busca por
   clave.** Una copia indexada de un ticket miente en cuanto cambia su estado.
2. **En proceso o HTTP lo decide el despliegue**, no el gusto: mismo proceso → en proceso (un punto
   de mantenimiento); procesos separados → HTTP con credenciales.
3. **Una tool nunca lanza: devuelve un resultado con estado.** Así el fallo es un dato que el grafo
   puede enrutar, no una excepción que lo rompe.
4. **Un timeout en una llamada que no lo tiene se consigue con un hilo**, sabiendo que el hilo no se
   puede matar.
5. **«Solo lectura» se garantiza con código, no con buenas intenciones**: lista blanca + test.
6. **Validar lo que devuelve un LLM** antes de usarlo como argumento de una tool (JSON mode + Pydantic).
7. **La honestidad se diseña**: la tool fallida no aporta datos, el aviso es obligatorio y el prompt
   prohíbe suponer.
8. **Los evals de enrutamiento solo valen en live.** Offline prueban la tubería.

---

## 28. Preguntas de repaso

1. ¿Por qué no se indexaron las incidencias en Qdrant? Da un ejemplo concreto de respuesta incorrecta que eso provocaría.
2. ¿Qué pregunta decide entre llamar a un servicio por HTTP o en proceso? ¿Qué tres «precios» de la opción en proceso se pagaron y cómo?
3. ¿Por qué `ListIncidentsInput.branches` es una lista? ¿Sigue la tool haciendo «una sola cosa»?
4. ¿Qué cuatro valores puede tener `ToolResult.status` y qué hace el grafo con cada uno?
5. ¿Cómo se impone un timeout a `store.get_incident_by_id`, que no acepta uno? ¿Qué pasa con el hilo si se agota?
6. ¿Cómo comprueba un test que las tools no escriben? ¿Por qué hacen falta dos tests distintos?
7. ¿Por qué los lectores por defecto importan `store` y `inventory_service` dentro de la función?
8. ¿Qué hacen `response_format={"type": "json_object"}` y `temperature=0` en el enrutador?
9. ¿Qué pasa si el enrutador devuelve `{"incident_id": 0}`? ¿Y si el LLM del enrutador no responde?
10. ¿Qué diferencia hay entre `context=None` y `context=[]` en `generate_answer`? ¿Qué saldría mal sin esa distinción?
11. ¿Qué es un reducer? ¿Qué pasaría con dos tools si `tool_results` no tuviera `operator.add`?
12. ¿Cómo sabe `next_step()` qué pasos del plan ya se hicieron?
13. ¿Por qué cada tool tiene su propio `path_map`? ¿Qué mostraba el diagrama antes?
14. Enumera las cuatro garantías de que el agente no inventa el estado de un ticket cuando la tool falla.
15. ¿Por qué los evals de enrutamiento en modo offline no demuestran que el agente enruta bien?
16. ¿Por qué no se construyó una tool de «incidencias graves»? ¿Cuál sería el camino correcto?

---

## 29. Ejercicios para practicar

1. **Añade un eval de paráfrasis**: «¿Cómo va el ticket N?» y «¿Nos quedan zapatillas blancas de la
   42?». Ejecútalos en live. Si fallan, mejora el prompt del enrutador **sin** copiar la pregunta.
2. **Elimina del prompt el ejemplo de Zaragoza** y lanza los evals live: ¿sigue acertando? Mide
   cuánto dependía del ejemplo.
3. **Atajo determinista**: antes del LLM, si la pregunta coincide con `incidencia (\d+)` y no tiene
   más contenido, crea el plan sin llamar al modelo. Añade al plan `source: "rule"` y compara el
   tiempo en el trace.
4. **RAG caído como fallback**: haz que un fallo de `retrieve` vaya a una recuperación (aviso + seguir)
   cuando el plan también tenga tools. ¿Qué tests del hito 25 cambian?
5. **Versión HTTP de `get_incident`**: escribe un lector alternativo con `httpx.get(..., timeout=4)`,
   login con una cuenta de servicio leída del `.env`, e inyéctalo con `read_incident=`. ¿Qué ganas y
   qué pierdes respecto a la versión en proceso?
6. **`statement_timeout`**: configura la conexión de Supabase para que una consulta no dure más de 3 s
   y comprueba que el hilo de la tool ya no se queda colgado.
7. **Prioridad**: escribe la propuesta (campos, valores, quién la fija) para el gestor de
   incidencias, y el cambio que haría falta en `ListIncidentsInput`.

---

## 30. Glosario

- **Capa de servicio**: las funciones que encapsulan la lógica y el acceso a datos de un dominio
  (`store.py`, `inventory_service.py`); los endpoints las llaman.
- **Contrato tipado**: definición validable de la entrada y la salida de una función (aquí, Pydantic).
- **Enrutador (router)**: el paso que decide qué fuentes consultar.
- **Few-shot**: ejemplos de entrada/salida incluidos en el prompt para guiar al modelo.
- **Fallback / ruta de recuperación**: el camino que sigue el grafo cuando algo no trae el dato.
- **JSON mode**: opción de la API de chat para que el modelo solo pueda responder con un JSON.
- **Lista blanca (allowlist)**: el conjunto cerrado de cosas permitidas; todo lo demás está prohibido.
- **Plan**: la salida del enrutador (`RoutePlan`).
- **Reducer**: la regla con que LangGraph combina lo que devuelve un nodo con el estado (`operator.add` = concatenar).
- **ThreadPoolExecutor**: grupo de hilos reutilizables de Python para ejecutar funciones en paralelo.
- **Timeout**: tiempo máximo de espera antes de rendirse.
- **Tool**: función que el agente usa para obtener datos o actuar fuera del modelo.
- **`ToolResult`**: lo que devuelve siempre una tool: estado, entrada, datos, tipo de excepción, duración.
