# Hito 25 — El asistente RAG como grafo de LangGraph (nodos, checkpoints, trace y evals)

Este documento explica, paso a paso y sin dar nada por sabido, cómo se convirtió el asistente RAG
del hito 24 en un **grafo de LangGraph** cuyas etapas se ven, se guardan y se pueden consultar
después. Está pensado para que **puedas rehacerlo tú desde cero**: qué es cada pieza, qué se
escribió, por qué así, cómo se comprueba, cómo leer lo que devuelve y qué errores aparecieron.

- Punto de partida: [hito_24.md](hito_24.md) (el RAG: `setup()`, `embed()`, `retrieve()`,
  `generate_answer()`, `query()` y `POST /knowledge/query`).
- Rama: `feature/langgraph-agent-base` (sale de `feature/rag-knowledge-base`).

| Commit | Paso |
|---|---|
| `339c04b` | Paso 1 — Dependencias: `langgraph` y `langgraph-checkpoint-sqlite` |
| `3fc8693` | Pasos 2-8 — El grafo (`data/pipelines/agent.py`), sus tests y los evals |
| `f180068` | Paso 9 — `POST /agent/query` y `GET /agent/runs/{run_id}` |
| (este documento) | `hito_25.md` |

---

## Índice

1. [El encargo](#1-el-encargo)
2. [Por qué un grafo: de «caja negra» a etapas visibles](#2-por-qué-un-grafo-de-caja-negra-a-etapas-visibles)
3. [LangGraph explicado desde cero](#3-langgraph-explicado-desde-cero)
4. [Mapa del proyecto: qué va en cada archivo](#4-mapa-del-proyecto-qué-va-en-cada-archivo)
5. [Paso 1 — Dependencias](#5-paso-1--dependencias)
6. [Paso 2 — Diseñar el grafo en papel](#6-paso-2--diseñar-el-grafo-en-papel)
7. [Paso 3 — El estado: mínimo y explícito](#7-paso-3--el-estado-mínimo-y-explícito)
8. [Paso 4 — Los nodos](#8-paso-4--los-nodos)
9. [Paso 5 — Las aristas condicionales](#9-paso-5--las-aristas-condicionales)
10. [Paso 6 — Compilar antes de ejecutar](#10-paso-6--compilar-antes-de-ejecutar)
11. [Paso 7 — Checkpointing](#11-paso-7--checkpointing)
12. [Paso 8 — El trace y run()](#12-paso-8--el-trace-y-run)
13. [Paso 9 — El endpoint](#13-paso-9--el-endpoint)
14. [Paso 10 — Tests y evals](#14-paso-10--tests-y-evals)
15. [Cómo interpretar las respuestas](#15-cómo-interpretar-las-respuestas)
16. [Cómo se comprobó](#16-cómo-se-comprobó)
17. [Errores que aparecieron y cómo se resolvieron](#17-errores-que-aparecieron-y-cómo-se-resolvieron)
18. [Lo que queda pendiente](#18-lo-que-queda-pendiente)
19. [Archivos creados y modificados](#19-archivos-creados-y-modificados)
20. [Checklist del encargo](#20-checklist-del-encargo)
21. [Lecciones clave](#21-lecciones-clave)
22. [Preguntas de repaso](#22-preguntas-de-repaso)
23. [Ejercicios para practicar](#23-ejercicios-para-practicar)
24. [Glosario](#24-glosario)

---

## 1. El encargo

El tech lead quiere que el RAG deje de ser una «caja negra». Hoy, `POST /knowledge/query` llama a
`query()`, que por dentro hace `retrieve()` y `generate_answer()`, y lo único que sale es el texto
final. Si una respuesta es mala no sabemos si:

- la pregunta llegó mal,
- la búsqueda no encontró el documento correcto (o encontró otro),
- o el modelo redactó mal a partir de un contexto correcto.

La petición: **meter el mismo proceso en un grafo de LangGraph**, con nodos de una sola
responsabilidad, y que **cada corrida quede trazada**. No se reescribe el RAG: se orquesta.

Tres reglas que no se pueden pasar por alto:

| # | Regla | Dónde se cumple |
|---|---|---|
| 1 | El grafo se **compila antes de cualquier ejecución**, para detectar errores estructurales en build y no en producción | `build_graph()` devuelve el grafo compilado; se compila en `docker build` (`--check`), al arrancar la API (lifespan) y en los tests |
| 2 | El **estado** entre nodos es **mínimo y explícito**, no el historial de la conversación | `AgentState`: `question`, `context`, `answer`, `error`. Nada más |
| 3 | Cada corrida produce un **trace consultable**, no solo la respuesta | Checkpoint SQLite tras cada nodo + `get_trace(run_id)` + `GET /agent/runs/{run_id}` |

Y además:

- Nodos mínimos: recibir la pregunta, `retrieve` (reutilizando `data/pipelines/rag.py`, sin
  duplicarlo) y generar la respuesta con `generate_answer(question, context)`.
- Aristas con **condiciones de salida explícitas**, al menos una condición real.
- **Checkpointing** en cada transición relevante.
- Al menos **3 evals** en `tests/pipelines/`, ejecutables con un solo comando, y al menos uno que
  compruebe que la respuesta sigue **anclada en la base de conocimiento**.
- Un **endpoint** (`POST /agent/query`) sin lógica de negocio propia, que nunca devuelva un stack trace.

---

## 2. Por qué un grafo: de «caja negra» a etapas visibles

Compara las dos versiones del mismo proceso:

```text
Hito 24 (función):     pregunta ──► query() ──► respuesta
                                     (dentro: retrieve + generate, invisible)

Hito 25 (grafo):       pregunta ──► receive_question ──► retrieve ──► generate_answer ──► respuesta
                                         │ checkpoint        │ checkpoint     │ checkpoint
                                         ▼                   ▼                ▼
                                    {"question": …}    {"context": […]}   {"answer": …}
```

En la versión grafo, **entre cada paso hay una foto del estado** (un *checkpoint*). Con esas fotos
se puede responder a posteriori: «¿qué chunks encontró la búsqueda para la pregunta de ayer de
Lucía?», «¿cuánto tardó el LLM?», «¿en qué nodo falló?».

Un grafo también hace **explícitas las decisiones**: «si la pregunta no es válida, no busques»,
«si la búsqueda falló, no llames al LLM». En una función son `if` escondidos; en el grafo son
aristas con nombre que se ven en el diagrama y se prueban por separado.

> El grafo **no hace el RAG más listo**: las respuestas son las mismas que con `query()`, porque
> llama exactamente a las mismas funciones. Lo que gana es **observabilidad** (ver qué pasó) y
> **estructura** (cada paso con una responsabilidad y una salida declarada).

---

## 3. LangGraph explicado desde cero

**LangGraph** es una librería de Python (del equipo de LangChain) para construir procesos —sobre
todo con LLMs— como **grafos de estados**: un conjunto de pasos (nodos) unidos por flechas
(aristas) que se van pasando un estado común. No necesitas LangChain para usarla: aquí los nodos
llaman a nuestras funciones normales de `rag.py`.

### Los conceptos, uno a uno

| Concepto | Qué es | En nuestro código |
|---|---|---|
| **Estado** (*state*) | Un diccionario con forma fija que viaja por el grafo. Cada nodo lo lee y devuelve **solo las claves que cambia** | `AgentState` (un `TypedDict`) |
| **`StateGraph`** | El «constructor» del grafo: le añades nodos y aristas | `graph = StateGraph(AgentState)` |
| **Nodo** (*node*) | Una función `estado → dict con cambios` | `receive_question`, `retrieve`, `generate_answer` |
| **Arista** (*edge*) | «Después de A, ve a B», siempre | `START → receive_question`, `generate_answer → END` |
| **Arista condicional** | «Después de A, llama a esta función de ruta; según lo que devuelva, ve a B o a C» | `route_after_question`, `route_after_retrieve` |
| **`START` / `END`** | Nodos especiales: por dónde entra el estado y dónde termina la corrida | `from langgraph.graph import START, END` |
| **Compilar** (`compile()`) | Validar la estructura y convertir el constructor en algo ejecutable. **Sin compilar no hay `invoke()`** | `graph.compile(checkpointer=…)` |
| **`invoke()`** | Ejecutar el grafo con un estado de entrada hasta llegar a `END`; devuelve el estado final | `agent.invoke({"question": …}, config)` |
| **Reducer** | Cómo se combina lo que devuelve un nodo con el estado. Por defecto: **sobrescribir** la clave | No usamos ninguno especial: cada clave la escribe un solo nodo |
| **Super-step** | Una «vuelta» del motor: ejecutar los nodos que tocan y aplicar sus cambios. Aquí, un nodo por super-step | 3 super-steps en una corrida completa |
| **Checkpointer** | El objeto que **guarda una foto del estado tras cada super-step** | `SqliteSaver` (un archivo SQLite) |
| **Checkpoint** | Una de esas fotos: valores del estado + qué nodo toca después + metadatos + fecha | 5 por corrida completa |
| **`thread_id`** | El «hilo» al que pertenecen los checkpoints. Mismo `thread_id` = misma historia | Uno nuevo (`uuid4`) por corrida = el `run_id` |
| **`get_state_history()`** | Devuelve todos los checkpoints de un hilo, del más nuevo al más viejo | La base de `get_trace()` |
| **`durability`** | Cuándo se escribe el checkpoint: `"sync"` (antes de seguir), `"async"` (en paralelo), `"exit"` (solo al final) | `"sync"`: cada transición queda guardada antes de la siguiente |

### Un grafo mínimo, para entender la mecánica

Antes de tocar el proyecto conviene ver un grafo de juguete (puedes pegarlo en un archivo y
ejecutarlo con `uv run python archivo.py`):

```python
from typing import TypedDict
from langgraph.graph import StateGraph, START, END
from langgraph.checkpoint.memory import InMemorySaver

class Estado(TypedDict, total=False):
    texto: str
    longitud: int

def limpiar(estado):            # un nodo: lee el estado, devuelve SOLO lo que cambia
    return {"texto": estado["texto"].strip()}

def medir(estado):
    return {"longitud": len(estado["texto"])}

g = StateGraph(Estado)
g.add_node("limpiar", limpiar)
g.add_node("medir", medir)
g.add_edge(START, "limpiar")
g.add_conditional_edges("limpiar", lambda e: "vacio" if not e["texto"] else "ok",
                        {"ok": "medir", "vacio": END})
g.add_edge("medir", END)
app = g.compile(checkpointer=InMemorySaver())

config = {"configurable": {"thread_id": "prueba-1"}}
print(app.invoke({"texto": "  hola  "}, config))       # {'texto': 'hola', 'longitud': 4}
for foto in app.get_state_history(config):
    print(foto.metadata["step"], foto.next, foto.values)
```

Fíjate en tres cosas: (1) `medir` recibe el texto ya limpio porque el estado se va actualizando;
(2) con `"  "` el grafo va de `limpiar` directamente a `END`; (3) `get_state_history` enseña una
foto por paso. Todo el hito es esto mismo, con las funciones del RAG.

### LangSmith (opcional)

**LangSmith** es el servicio web de LangChain para ver traces de LangGraph/LangChain en un panel.
Si pones en `.env` `LANGSMITH_TRACING=true` y `LANGSMITH_API_KEY=…` (cuenta en
smith.langchain.com), LangGraph envía **automáticamente** cada corrida, con su nombre
(`trackflow_rag_agent`), etiquetas y el `run_id` en los metadatos. No hace falta código extra.

Aquí **no depende de LangSmith**: el trace se guarda en local (SQLite) y se consulta con la API.
Motivos: no enviar a un tercero las preguntas de los clientes sin decidirlo, funcionar sin cuenta
ni red, y que los tests puedan comprobar el trace. Los tests fuerzan `LANGSMITH_TRACING=false`.

---

## 4. Mapa del proyecto: qué va en cada archivo

```text
data/process/rag.py          (hito 24, sin cambios)  setup(), embed(), get_settings()...
data/pipelines/rag.py        (hito 24)  retrieve(), generate_answer(), query()
                             + validate_question(): la validación de query(), ahora compartida
data/pipelines/agent.py      NUEVO  el grafo: estado, nodos, aristas, compilación,
                                    checkpointer, run() y get_trace(); CLI --check / --trace
services/routers/agent.py    NUEVO  POST /agent/query y GET /agent/runs/{run_id}
services/api/main.py         registra el router y compila el grafo al arrancar (lifespan)
tests/pipelines/test_agent_graph.py   NUEVO  estructura, compilación, checkpoints, trace (dobles)
tests/pipelines/test_agent_evals.py   NUEVO  evals con la base de conocimiento real
tests/knowledge/test_agent_endpoint.py NUEVO contrato HTTP del endpoint y sus errores
Dockerfile                   compila el grafo en `docker build`
.env.example / .gitignore    AGENT_CHECKPOINTS_DB, LANGSMITH_*, /data/agent/
```

¿Por qué el grafo vive en `data/pipelines/` y no en `services/`? Porque es **la lógica** del
asistente, igual que `rag.py`; `services/` solo la expone por HTTP. Así se puede usar desde la
CLI, desde los tests o desde otro servicio sin arrancar FastAPI.

---

## 5. Paso 1 — Dependencias

```bash
uv add langgraph                       # el motor del grafo (trae langgraph-checkpoint, langchain-core…)
uv add langgraph-checkpoint-sqlite     # un checkpointer que guarda en un archivo SQLite
```

`uv add` hace tres cosas: añade la línea a `pyproject.toml`, resuelve versiones y las fija en
`uv.lock`, e instala en `.venv`. Comprobar:

```bash
uv run python -c "import importlib.metadata as m; print(m.version('langgraph'))"   # 1.3.3
```

**¿Por qué el paquete SQLite?** `langgraph` trae `InMemorySaver`, que guarda los checkpoints en
la memoria del proceso: al reiniciar la API desaparecerían todos los traces. Con `SqliteSaver`
quedan en un archivo (`data/agent/checkpoints.sqlite`), sin montar otro servicio.

**La imagen Docker** no lee `pyproject.toml`: instala `services/requirements.txt`. Hay que
regenerarlo:

```bash
uv pip compile pyproject.toml --universal -o services/requirements.txt
```

El `--universal` es importante: ver el [error 1](#17-errores-que-aparecieron-y-cómo-se-resolvieron).

---

## 6. Paso 2 — Diseñar el grafo en papel

Antes de escribir código se decide **qué nodos, qué estado y qué decisiones**. El resultado:

```mermaid
graph TD;
    __start__([START]) --> receive_question;
    receive_question -. valid .-> retrieve;
    receive_question -. failed .-> __end__([END]);
    retrieve -. retrieved .-> generate_answer;
    retrieve -. failed .-> __end__;
    generate_answer --> __end__;
```

(Este diagrama lo genera el propio grafo: `uv run python -m data.pipelines.agent --check`. Las
líneas punteadas son aristas condicionales; el texto, el nombre de la salida.)

### Las decisiones, y por qué

**1. Tres nodos, uno por responsabilidad.** Cada nodo llama a UNA función que ya existía:

| Nodo | Responsabilidad | Llama a | Escribe en el estado |
|---|---|---|---|
| `receive_question` | Aceptar o rechazar la entrada | `rag.validate_question()` | `question` (limpia) |
| `retrieve` | Buscar en la base de conocimiento | `rag.retrieve()` | `context` |
| `generate_answer` | Redactar la respuesta con ese contexto | `rag.generate_answer()` | `answer` |

No se separó `build_messages()` en un nodo propio: es una función pura dentro de
`generate_answer()` y no hay ninguna decisión entre armar el prompt y llamar al modelo. Un nodo
de más sería ruido en el trace.

**2. Las condiciones reales son de error.** Tras `receive_question`: si la pregunta está vacía o
es demasiado larga, **no se busca ni se paga el LLM**: se va a `END`. Tras `retrieve`: si Qdrant o
el modelo de embeddings fallan, **no se llama al LLM**. Son decisiones con efecto real (coste y
mensaje de error distinto), no una secuencia fija disfrazada.

**3. ¿Y si `retrieve` no encuentra nada?** Era tentador añadir una rama «sin contexto → respuesta
fija sin LLM». **No se hizo**, porque contradice una regla del hito 24: *la respuesta SIEMPRE la
redacta el modelo*, que con el contexto vacío dice «No tengo esa información en la base de
conocimiento de TrackFlow». Con 0 chunks se sigue por `retrieved`. El trace lo deja visible igual:
`"context": []`.

**4. Un `thread_id` por corrida.** El asistente no conversa: cada pregunta es independiente. Si
todas las preguntas compartieran hilo, el estado de una se mezclaría con la siguiente y el trace
sería una lista interminable. Con uno por corrida, `thread_id` = `run_id` = la llave del trace.

---

## 7. Paso 3 — El estado: mínimo y explícito

```python
class AgentError(TypedDict):
    node: str           # el nodo que falló
    kind: ErrorKind     # categoría estable: el endpoint la traduce a un código HTTP
    message: str        # texto claro para el usuario (nunca el texto de la excepción)
    exception: str      # solo el TIPO de excepción, para depurar sin filtrar detalles internos


class AgentState(TypedDict, total=False):
    question: str                     # entrada; receive_question la deja limpia
    context: list[dict[str, Any]]     # salida de retrieve: payload + score de cada chunk
    answer: str                       # salida de generate_answer: el texto que verá el usuario
    error: AgentError                 # solo si un nodo falló; las aristas lo miran para ir a END
```

- **`TypedDict`** es un diccionario normal de Python con las claves y tipos declarados. LangGraph
  lo usa para saber qué «canales» tiene el estado; si un nodo devuelve una clave que no existe,
  falla.
- **`total=False`** significa «ninguna clave es obligatoria»: al entrar solo existe `question`;
  `context` aparece después de `retrieve`, etc.

### La pregunta que hay que hacerse por cada clave

> ¿La necesita algún nodo para hacer su trabajo **o para decidir el siguiente paso**?

| Clave | Quién la escribe | Quién la lee | Por qué existe |
|---|---|---|---|
| `question` | entrada / `receive_question` | `retrieve`, `generate_answer` | Sin ella no hay nada que buscar |
| `context` | `retrieve` | `generate_answer` | Pasar los chunks **sin recuperar dos veces** |
| `answer` | `generate_answer` | quien llama (`run()`) | Es el resultado |
| `error` | cualquier nodo que falle | las dos funciones de ruta | Decidir si se sigue o se termina |

**Lo que NO está, a propósito:** el historial de mensajes (no hay conversación), el prompt
armado (es un detalle interno de `generate_answer`), las puntuaciones aparte (ya van en cada
chunk), el usuario o la hora (los pone el endpoint en el log), el trace (lo producen los
checkpoints, no hace falta arrastrarlo). Un estado pequeño hace que cada checkpoint sea pequeño,
que el trace se lea de un vistazo, y que sea obvio de qué depende cada nodo.

---

## 8. Paso 4 — Los nodos

Los tres nodos se definen **dentro** de `build_graph()` para poder inyectarles dobles en los tests:

```python
def build_graph(*, checkpointer=None, retrieve_fn=None, generate_fn=None):

    @_records_failures(RECEIVE_QUESTION)
    def receive_question(state: AgentState) -> dict:
        return {"question": rag.validate_question(state.get("question"))}

    @_records_failures(RETRIEVE)
    def retrieve(state: AgentState) -> dict:
        return {"context": (retrieve_fn or rag.retrieve)(state["question"])}

    @_records_failures(GENERATE_ANSWER)
    def generate_answer(state: AgentState) -> dict:
        return {"answer": (generate_fn or rag.generate_answer)(state["question"], state.get("context", []))}
    ...
```

Cada nodo es **una línea**: toda la lógica sigue en `rag.py`, una sola vez. Eso es «reutilizar
sin duplicar».

### `validate_question()`: el único cambio en `rag.py`

`query()` tenía dentro la validación (vacía, más de 1 000 caracteres). Copiarla en el nodo habría
duplicado la regla; se extrajo a una función y ahora la usan los dos:

```python
def validate_question(question: str | None) -> str:
    question = (question or "").strip()
    if not question:
        raise ValueError("La pregunta está vacía")
    if len(question) > MAX_QUESTION_CHARS:
        raise ValueError(f"La pregunta supera los {MAX_QUESTION_CHARS} caracteres")
    return question

def query(question: str) -> str:
    question = validate_question(question)
    return generate_answer(question, retrieve(question))
```

`query()` se comporta igual que antes (sus 40 tests siguen en verde).

### El decorador `_records_failures`: los fallos son parte del estado

Si un nodo lanza una excepción y nadie la captura, `invoke()` revienta y el trace queda a medias.
En su lugar, cada nodo va envuelto en un **decorador** (una función que envuelve a otra) que
convierte la excepción en `{"error": …}`:

```python
def _records_failures(node: str):
    def decorator(function):
        @wraps(function)
        def wrapper(state):
            try:
                return function(state)
            except Exception as error:
                failure = _classify(node, error)
                logger.warning("agent_node_failed node=%s kind=%s exception=%s detail=%s", ...)
                return {"error": failure}
        return wrapper
    return decorator
```

Resultado: el fallo **queda en el checkpoint del nodo que falló** (se ve en el trace), la arista
siguiente lo detecta y va a `END`, y el detalle técnico (`detail=…`) va **solo al log**.

`_classify()` traduce la excepción a una categoría estable (`kind`) con un mensaje seguro:

| `kind` | Cuándo | Mensaje para el usuario |
|---|---|---|
| `invalid_question` | `ValueError` en `receive_question` | El de `validate_question()` («La pregunta está vacía») |
| `misconfigured` | `RagConfigError` (falta `RAG_GENERATION_MODEL`, la clave…) | «El asistente no está configurado: revisa las variables RAG_* del servidor» |
| `knowledge_base_unavailable` | Cualquier otra excepción en `retrieve` (Qdrant caído…) | «La base de conocimiento no está disponible en este momento» |
| `generation_failed` | `RagGenerationError` (el LLM falló o devolvió vacío) | «El modelo de generación no respondió; inténtalo de nuevo» |
| `internal` | Cualquier otra cosa (un bug) | «El asistente falló de forma inesperada; inténtalo de nuevo» |

Son las mismas categorías que ya distinguía `POST /knowledge/query`, pero ahora las decide el
grafo y quedan registradas.

---

## 9. Paso 5 — Las aristas condicionales

Una **función de ruta** recibe el estado y devuelve el **nombre de una salida** (no el nombre de
un nodo). Un mapa (`path_map`) traduce cada salida a su destino:

```python
def route_after_question(state) -> Literal["valid", "failed"]:
    return "failed" if state.get("error") else "valid"

def route_after_retrieve(state) -> Literal["retrieved", "failed"]:
    return "failed" if state.get("error") else "retrieved"

graph.add_edge(START, RECEIVE_QUESTION)
graph.add_conditional_edges(RECEIVE_QUESTION, route_after_question, {"valid": RETRIEVE, "failed": END})
graph.add_conditional_edges(RETRIEVE, route_after_retrieve, {"retrieved": GENERATE_ANSWER, "failed": END})
graph.add_edge(GENERATE_ANSWER, END)
```

Por qué así:

- **Nombres de salida con significado** (`valid`, `failed`, `retrieved`): el diagrama y el código
  dicen *por qué* se va a cada sitio, no solo *a dónde*.
- **El `path_map` declara todas las salidas posibles**. Sin él, LangGraph no sabría a dónde puede
  ir la arista hasta ejecutarla: no podría validarla al compilar ni dibujarla.
- **Las funciones de ruta solo leen**, no hacen trabajo. Son tan simples que se prueban con
  diccionarios a mano (`test_routes_read_only_the_error_key`).
- `generate_answer → END` es fija: después de generar no hay nada que decidir (si falló, el error
  ya está en el estado y la corrida termina igual).

---

## 10. Paso 6 — Compilar antes de ejecutar

```python
return graph.compile(checkpointer=checkpointer, name=GRAPH_NAME)
```

`compile()` **valida la estructura** y lanza `ValueError` si, por ejemplo:

- una arista apunta a un nodo que no existe (`add_edge("receive_question", "retrive")` → *Found
  edge ending at unknown node `retrive`*),
- un `path_map` lleva a un destino inexistente,
- no hay arista que salga de `START`.

Y solo el grafo compilado tiene `invoke()`, `stream()` y `get_state_history()`: **es imposible
ejecutarlo sin compilarlo**. La regla del tech lead es que esa validación ocurra **antes** de que
llegue un usuario. Se compila en cuatro momentos, del más temprano al más tardío:

| Momento | Cómo | Si la estructura está rota… |
|---|---|---|
| Tests (CI) | `test_the_graph_compiles_with_the_expected_nodes_and_branches` | el test falla |
| `docker build` | `RUN python -m data.pipelines.agent --check` en el `Dockerfile` | la imagen no se construye |
| Arranque de la API | `rag_agent.get_agent()` en el `lifespan` de `main.py` | uvicorn no arranca |
| A mano | `uv run python -m data.pipelines.agent --check` | se ve el error en la consola |

`get_agent()` lleva `@lru_cache(maxsize=1)`: se compila **una vez por proceso** y todas las
peticiones reutilizan el mismo grafo compilado.

Pruébalo tú:

```bash
uv run python -m data.pipelines.agent --check
# Grafo 'trackflow_rag_agent' compilado: nodos ['receive_question', 'retrieve', 'generate_answer']
# graph TD; ... (diagrama Mermaid: pégalo en https://mermaid.live para verlo dibujado)
```

Y para **ver fallar** la compilación: cambia en `build_graph()` `{"valid": RETRIEVE, …}` por
`{"valid": "retrive", …}` y vuelve a ejecutar `--check` (deshaz el cambio después).

---

## 11. Paso 7 — Checkpointing

### El checkpointer

```python
def open_checkpointer(path=None):
    from langgraph.checkpoint.sqlite import SqliteSaver
    path = str(path or os.getenv("AGENT_CHECKPOINTS_DB", "").strip() or DEFAULT_CHECKPOINTS_DB)
    if path != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    saver = SqliteSaver(sqlite3.connect(path, check_same_thread=False))
    saver.setup()
    return saver
```

- **Ruta**: `AGENT_CHECKPOINTS_DB` o, por defecto, `data/agent/checkpoints.sqlite` (ignorado en
  git; en la imagen Docker queda en `/app/data/agent/`, el volumen de datos). `":memory:"` = en
  memoria, lo que usan los tests.
- **`check_same_thread=False`**: SQLite, por defecto, prohíbe usar una conexión desde un hilo
  distinto al que la creó. FastAPI ejecuta cada petición `def` en un hilo de su pool, así que hay
  que permitirlo; `SqliteSaver` protege los accesos con su propio candado (*lock*).
- **`saver.setup()`** crea las tablas si no existen: `checkpoints` (una fila por foto) y `writes`
  (lo que escribió cada nodo).

### Cuándo se guarda: en cada transición

```python
agent.invoke({"question": question}, config, durability="sync")
```

Con `durability="sync"`, LangGraph **escribe el checkpoint antes de empezar el siguiente nodo**.
Si el proceso muere a mitad, lo guardado es exactamente lo que había hasta el último nodo
terminado. En una corrida completa salen 5 checkpoints:

| # | `step` | Estado guardado | Siguiente (`next`) |
|---|---|---|---|
| 1 | -1 (input) | `{}` | `__start__` |
| 2 | 0 | `{question: "  ¿…?  "}` (tal cual llegó) | `receive_question` |
| 3 | 1 | `{question: "¿…?"}` (limpia) | `retrieve` |
| 4 | 2 | `+ context` | `generate_answer` |
| 5 | 3 | `+ answer` | `()` (nada: terminó) |

Si la pregunta es inválida: 3 checkpoints (input, antes de `receive_question`, después). Si falla
`retrieve`: 4.

### Mirar el SQLite por dentro (opcional)

```bash
uv run python -c "import sqlite3; c=sqlite3.connect('data/agent/checkpoints.sqlite'); print(c.execute('select thread_id, count(*) from checkpoints group by thread_id').fetchall())"
```

Cada `thread_id` es un `run_id`. Los valores van serializados (binario), por eso se leen con
`get_state_history()` y no con SQL.

---

## 12. Paso 8 — El trace y run()

### `run()`: una corrida

```python
def run(question, *, agent=None) -> AgentRun:
    agent = agent or get_agent()
    run_id = str(uuid.uuid4())
    config = {
        "configurable": {"thread_id": run_id},
        "run_name": GRAPH_NAME, "tags": ["trackflow", "rag-agent"], "metadata": {"run_id": run_id},
    }
    final = agent.invoke({"question": question}, config, durability="sync")
    trace = get_trace(run_id, agent=agent)
    return AgentRun(run_id=run_id, answer=final.get("answer"), error=final.get("error"), trace=trace)
```

`run_name`, `tags` y `metadata` no cambian nada en local; son lo que verías en LangSmith si lo
activas.

### `get_trace()`: reconstruir la corrida desde los checkpoints

No se guarda un trace aparte: **el trace son los checkpoints**, leídos en orden. Cada
`StateSnapshot` que devuelve `get_state_history()` trae:

- `values`: el estado en ese momento,
- `next`: qué nodo(s) iban a ejecutarse,
- `tasks`: esos nodos, cada uno con `result` = **lo que devolvió** al ejecutarse,
- `created_at`: la hora del checkpoint,
- `config["configurable"]["checkpoint_id"]`: su identificador.

El algoritmo: ordenar del más viejo al más nuevo y recorrer las parejas (antes, después). Por cada
`task` de «antes» (saltando `__start__`, que solo copia la entrada) sale un paso: nodo, salida
(`task.result`), duración (`después.created_at − antes.created_at`) y el checkpoint que dejó.

`summarize_update()` resume el contexto a `source_document`, `chunk_index`, `section` y `score`:
**nunca el texto de los chunks** (regla del hito 24; además ese texto ya está en los `.md`).

### Un trace real (modelos de 4Geeks, 15/12/2026)

```json
{
  "run_id": "7aea9b77-0630-4454-8390-f64ecbe39379",
  "graph": "trackflow_rag_agent",
  "status": "completed",
  "nodes": ["receive_question", "retrieve", "generate_answer"],
  "steps": [
    {"step": 1, "node": "receive_question",
     "output": {"question": "¿Cuál es la ventana de devolución estándar?"},
     "duration_ms": 0.8, "checkpoint_id": "1f1f8771-9b71-64af-8001-df232ba6187c"},
    {"step": 2, "node": "retrieve",
     "output": {"context": [
       {"source_document": "returns-policy", "chunk_index": 1,
        "section": "Política de Devoluciones > Ventana de devolución estándar", "score": 0.728},
       {"source_document": "returns-policy", "chunk_index": 0,
        "section": "Política de Devoluciones > El proceso estándar de devoluciones (reverse logistics) de TrackFlow…",
        "score": 0.46}]},
     "duration_ms": 488.2, "checkpoint_id": "1f1f8771-a019-61c7-8002-dc97c572c0df"},
    {"step": 3, "node": "generate_answer",
     "output": {"answer": "La ventana de devolución estándar es de 30 días desde la entrega, salvo que la marca haya configurado una ventana distinta en su contrato.\n\nFuente: Política de Devoluciones"},
     "duration_ms": 998.3, "checkpoint_id": "1f1f8771-a99e-6742-8003-9041456b847c"}
  ],
  "checkpoints": 5,
  "error": null,
  "started_at": "2026-12-15T11:03:04.139931+00:00",
  "finished_at": "2026-12-15T11:03:05.628638+00:00"
}
```

Lo que se aprende de un vistazo: la búsqueda encontró **2 chunks**, los dos de la política de
devoluciones, el mejor con 0,728 (muy por encima del umbral 0,41); el LLM tardó ~1 s y la búsqueda
~0,5 s (la mayor parte, la llamada a la API de embeddings).

### Los campos del trace

| Campo | Significado |
|---|---|
| `run_id` | El `thread_id` de la corrida: la llave para volver a consultarla |
| `status` | `completed` (terminó con respuesta) · `failed` (un nodo registró un `error`) · `incomplete` (quedaron nodos pendientes: el proceso murió a mitad) |
| `nodes` | Los nodos ejecutados, en orden. Lo primero que hay que mirar |
| `steps[].output` | Lo que devolvió cada nodo (el cambio que hizo en el estado) |
| `steps[].duration_ms` | Tiempo entre el checkpoint anterior y el suyo ≈ duración del nodo |
| `checkpoints` | Cuántas fotos se guardaron (5 = completa; 3 = cortó en el primer nodo) |
| `error` | El `AgentError` si falló algo; `null` si no |

### Por CLI

```bash
uv run python -m data.pipelines.agent "¿Cuál es la ventana de devolución estándar?"   # trace + respuesta
uv run python -m data.pipelines.agent --trace 7aea9b77-0630-4454-8390-f64ecbe39379     # un trace guardado
```

(Las dos necesitan Qdrant arriba con la colección indexada, como en el hito 24:
`docker compose up -d qdrant` y `uv run python -m data.process.rag`.)

---

## 13. Paso 9 — El endpoint

`services/routers/agent.py` **convive** con `POST /knowledge/query` (la pantalla del backoffice
sigue usando ese). Dos rutas, las dos con JWT:

```text
POST /agent/query        {"question": "..."}  → 200 {"run_id", "answer", "trace"}
GET  /agent/runs/{id}                         → 200 el trace guardado · 404 si no existe
```

### Sin lógica de negocio

```python
@router.post("/query", response_model=AgentAnswer)
def ask_agent(body: AgentQuestion, user=Depends(get_current_user)):
    try:
        result = agent.run(body.question)
    except Exception as error:
        logger.exception(...)
        raise HTTPException(500, {"message": AGENT_UNAVAILABLE})
    if result.error:
        raise HTTPException(STATUS_BY_ERROR_KIND.get(result.error["kind"], 500),
                            {"message": ..., "kind": ..., "failed_node": ..., "run_id": ...})
    return AgentAnswer(run_id=result.run_id, answer=result.answer, trace=result.trace)
```

Solo hace tres cosas: invocar el grafo, traducir `kind` a un código HTTP y dar forma a la
respuesta. **Ni siquiera valida la pregunta**: el modelo Pydantic solo exige que `question` sea un
texto; que no esté vacía ni pase de 1 000 caracteres lo decide `receive_question`, para que **ese
rechazo también quede en el trace** (con `/knowledge/query` el 422 de Pydantic no dejaba rastro).

### Errores: siempre claros, nunca un stack trace

| Código | Cuándo | `detail` |
|---|---|---|
| 422 | Cuerpo mal formado (falta `question`, no es texto) — lo dice Pydantic | lista de errores de validación |
| 422 | Pregunta vacía o > 1 000 caracteres — `invalid_question` | `{message, kind, failed_node: "receive_question", run_id}` |
| 503 | `misconfigured` o `knowledge_base_unavailable` | ídem, con el nodo que falló |
| 502 | `generation_failed` (el LLM no respondió) | ídem |
| 500 | `internal` (un bug en un nodo) | ídem |
| 500 | Fallo **fuera** de los nodos (p. ej. el SQLite de checkpoints) | `{"message": "El agente no pudo ejecutarse; inténtalo de nuevo más tarde"}` |
| 401 | Sin JWT | |
| 404 | `GET /agent/runs/{id}` de un id que no existe | |

En los errores de nodo va el `run_id`: con él, `GET /agent/runs/{run_id}` enseña hasta dónde llegó.
El texto de la excepción (hosts, nombres de variables, URLs) **solo va al log**; los tests lo
comprueban buscando esas cadenas en la respuesta.

### Probarlo a mano

```bash
docker compose up -d qdrant && uv run python -m data.process.rag     # la base de conocimiento
uv run uvicorn services.api.main:app --reload                         # compila el grafo al arrancar
```

En `http://localhost:8000/docs`: `POST /auth/login` → copia el token → **Authorize** → `POST
/agent/query`. O con curl:

```bash
curl -s -X POST http://localhost:8000/agent/query \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"question": "¿Cuál es la ventana de devolución estándar?"}'

curl -s http://localhost:8000/agent/runs/<run_id> -H "Authorization: Bearer $TOKEN"
```

---

## 14. Paso 10 — Tests y evals

Hay tres archivos, con tres objetivos distintos:

| Archivo | Prueba | Qué es real |
|---|---|---|
| `tests/pipelines/test_agent_graph.py` (10 tests) | La **estructura**: compila, aristas, estado mínimo, 5 checkpoints, trace en orden, trace consultable y que sobrevive a un reinicio (SQLite en archivo), fallos registrados | Nada del RAG: dobles de `retrieve`/`generate` |
| `tests/pipelines/test_agent_evals.py` (5 evals) | La **calidad**: pregunta → criterio verificable sobre el trace y la respuesta | Documentos, chunking, `setup()`, embeddings y `retrieve()` reales |
| `tests/knowledge/test_agent_endpoint.py` (14 tests) | El **contrato HTTP**: 200, 401, 404, 422, 502, 503, 500 y que no se filtra nada | El grafo compilado, con dobles |

### Los evals

Un **eval** es un caso de prueba de un sistema con IA: una entrada fija y un criterio que se puede
comprobar automáticamente sobre la salida (o, aquí, también sobre el trace). Se escribieron como
datos (`EvalCase`) y un único test parametrizado que los recorre:

| Eval | Pregunta | Criterio verificable |
|---|---|---|
| `politica_devoluciones_anclada` | ¿Cuál es la ventana de devolución estándar? | Nodos: los 3. `retrieve` trae `returns-policy` y la sección «Ventana de devolución estándar». El prompt que recibe el LLM contiene «30 días desde la entrega». (live) La respuesta contiene «30 días» y «Fuente: Política de Devoluciones» |
| `transportista_aragon_rural` | ¿Qué transportista tiene mejor cobertura en las zonas rurales de Aragón? | `carrier-coverage`, sección «España (Zaragoza)», «SEUR: mejor cobertura…» en el prompt. (live) «SEUR» en la respuesta |
| `fuera_de_dominio_sin_contexto` | ¿Cuál es la capital de Francia? | `retrieve` devuelve `[]`, pero **se llama igual** al LLM con el contexto vacío. (live) «No tengo esa información» |
| `pregunta_vacia_corta_en_el_primer_nodo` | `"   "` | Nodos: solo `receive_question`. `status: failed`, `kind: invalid_question`. **0 llamadas al LLM** |
| `test_eval_llm_failure_…` | ¿Cuál es la ventana…? con un LLM que da timeout | Los 3 nodos, `retrieve` SÍ encontró `returns-policy`, el error es de `generate_answer` (`generation_failed`) y la URL del LLM no aparece en el trace |

El primero es el de **anclaje**: si alguien cambia el chunking, el umbral o el prompt y la
política de devoluciones deja de llegar al modelo, este eval falla.

### Dos modos, un solo comando

```bash
uv run python -m pytest tests/pipelines/test_agent_evals.py -v                       # offline
AGENT_EVALS_LIVE=1 uv run python -m pytest tests/pipelines/test_agent_evals.py -v    # live
```

En PowerShell el segundo es: `$env:AGENT_EVALS_LIVE=1; uv run python -m pytest tests/pipelines/test_agent_evals.py -v`.

| | offline (por defecto) | live (`AGENT_EVALS_LIVE=1`) |
|---|---|---|
| Documentos, chunking, `setup()` | reales | reales |
| Embeddings | fastembed local | los del `.env` (4Geeks) |
| Qdrant | en memoria (`QdrantClient(":memory:")`) | en memoria |
| LLM | `RecordingLLM`: guarda el prompt, responde «Respuesta de prueba.» | el de `RAG_GENERATION_MODEL` |
| Qué demuestra | Que el dato correcto **llega** al modelo | Además, que la respuesta **lo contiene** |
| Coste / red | ninguno | ~4 llamadas al LLM + embeddings |

¿Por qué los dos? Offline corre en cada `pytest` (rápido, gratis, determinista). Live es el que de
verdad mide la respuesta del modelo, pero cuesta dinero y depende de la red: se lanza a mano antes
de entregar o al cambiar el prompt o el modelo. Detalle de la fixture: `tests/conftest.py` borra
la clave del `.env` para todos los tests; el modo live la vuelve a leer con `dotenv_values()`.

### Todo de golpe

```bash
uv run python -m pytest tests/pipelines/test_agent_graph.py tests/pipelines/test_agent_evals.py tests/knowledge -v
```

---

## 15. Cómo interpretar las respuestas

Una guía rápida para leer cualquier resultado del agente. **Mira primero `nodes` y `status`.**

| `nodes` | `status` | HTTP | Qué pasó | Qué revisar |
|---|---|---|---|---|
| los 3 | `completed`, `context` con chunks | 200 | Camino feliz | Que las `section` recuperadas tengan sentido para la pregunta |
| los 3 | `completed`, `context: []` | 200 | Nada superó el umbral; el modelo dijo «No tengo esa información» | Si la pregunta SÍ debía tener respuesta: problema de **retrieval** (umbral, chunking, documento ausente), no del LLM |
| los 3 | `completed`, pero respuesta mala | 200 | El contexto llegó: mira si era el correcto | Contexto correcto + respuesta mala = problema de **generación** (prompt/modelo). Contexto incorrecto = **retrieval** |
| `receive_question` | `failed`, `invalid_question` | 422 | Pregunta vacía o demasiado larga | La entrada del cliente |
| `receive_question`, `retrieve` | `failed`, `knowledge_base_unavailable` | 503 | Qdrant caído, colección inexistente o la API de embeddings falló | `docker compose ps`, logs `agent_node_failed` |
| `receive_question`, `retrieve` o los 3 | `failed`, `misconfigured` | 503 | Falta una variable `RAG_*` | `.env` |
| los 3 | `failed`, `generation_failed` | 502 | El LLM dio error o respuesta vacía | Clave, red, cuota de 4Geeks |
| — | `incomplete` | — | El proceso murió con nodos pendientes | Logs del servidor de esa hora |

Esa tabla es exactamente lo que no se podía hacer con la «caja negra»: **separar fallos de
búsqueda de fallos de redacción**.

---

## 16. Cómo se comprobó

- `uv run python -m pytest tests -q`: **1283 passed** con todo el proyecto (el test de
  caracterización de la API se actualizó para incluir las 2 rutas nuevas).
- `AGENT_EVALS_LIVE=1 … test_agent_evals.py`: **5 passed** contra los modelos reales de 4Geeks
  (`pplx-embed-v1-0.6b` para embeddings y `gpt-6-luna` para generar).
- `uv run python -m data.pipelines.agent --check`: compila y dibuja el diagrama de la sección 6.
- Corridas reales revisadas a mano (15/12/2026): la ventana de devolución (trace de la sección 12)
  y «¿Cuál es la capital de Francia?» → `context: []`, respuesta «No tengo esa información en la
  base de conocimiento de TrackFlow.»

---

## 17. Errores que aparecieron y cómo se resolvieron

**1. `uv pip compile` sin `--universal` rompía la imagen Docker.** La primera regeneración de
`services/requirements.txt` quitó los marcadores de plataforma: `pywin32==312 ; sys_platform ==
'win32'` pasó a `pywin32==312` a secas, y `pip install` en Linux habría fallado (pywin32 solo
existe en Windows). Causa: sin `--universal`, uv resuelve solo para la máquina actual (Windows).
Solución: `git checkout services/requirements.txt` y regenerar con `--universal`. Lección: revisa
siempre el `git diff` de un archivo generado.

**2. Un test que comprobaba «el texto del chunk no sale» fallaba.** El doble del chunk decía «30
días desde la entrega» y la respuesta falsa también: el texto aparecía, pero por la respuesta, no
por el chunk. Solución: un texto de chunk imposible de confundir (`TEXTO-DEL-CHUNK-QUE-NO-DEBE-SALIR`).
Lección: en un test de «X no aparece», X debe ser único.

**3. Con fastembed, «¿Quién gestiona una devolución internacional?» recupera el chunk equivocado.**
Al probar preguntas para los evals offline, el modelo local trajo un chunk del SLA (0,456) en vez
del de devoluciones internacionales. No es un fallo del grafo sino del modelo de embeddings local
(más pequeño que el de 4Geeks, que sí la acierta: Recall@3 = 100 % en el hito 24). Se eligió para
el eval otra pregunta de otro documento (Aragón rural → SEUR) y se anota como pendiente. **Esto es
justo lo que el trace permite ver**: sin él solo habríamos visto una respuesta rara.

**4. Una duda que conviene aclarar: «5 checkpoints para 3 nodos».** No es un error: LangGraph
guarda uno de la entrada (`step -1`), uno antes del primer nodo (`step 0`) y uno después de cada
nodo. `test_a_checkpoint_is_saved_after_every_node` lo fija.

---

## 18. Lo que queda pendiente

- **La pantalla del backoffice sigue usando `/knowledge/query`.** Pasarla a `/agent/query` daría
  `run_id` y trace (por ejemplo, un enlace «ver cómo se respondió»).
- **Los checkpoints crecen sin límite.** Cada pregunta deja 3-5 filas en SQLite. Haría falta una
  limpieza periódica (p. ej. borrar hilos de más de 30 días) o un checkpointer en Postgres.
- **SQLite es de una sola máquina.** Con varias réplicas de la API, cada una tendría su archivo y
  `GET /agent/runs/{id}` solo encontraría las corridas propias. Solución: `langgraph-checkpoint-postgres`.
- **LangSmith no está activado.** Está preparado (`LANGSMITH_*` en `.env.example`); falta decidir
  si se pueden enviar preguntas de clientes a un servicio externo.
- **`GET /agent/runs/{id}` no comprueba quién hizo la corrida**: cualquier usuario con sesión que
  conozca el `run_id` (un UUID aleatorio) puede leer el trace. Si hiciera falta, guardar el
  `user_id` en los metadatos y filtrar.
- **fastembed y las devoluciones internacionales** (error 3): ampliar los evals offline cuando se
  cambie el modelo local o el chunking.

---

## 19. Archivos creados y modificados

| Archivo | Cambio |
|---|---|
| `data/pipelines/agent.py` | **Nuevo.** Estado, nodos, aristas, `build_graph()`, `open_checkpointer()`, `get_agent()`, `run()`, `get_trace()`, CLI |
| `data/pipelines/rag.py` | `validate_question()` extraída de `query()` |
| `services/routers/agent.py` | **Nuevo.** `POST /agent/query`, `GET /agent/runs/{run_id}` |
| `services/api/main.py` | Registra el router; compila el grafo en el `lifespan` |
| `tests/pipelines/test_agent_graph.py` | **Nuevo.** 10 tests de estructura, checkpoints y trace |
| `tests/pipelines/test_agent_evals.py` | **Nuevo.** 5 evals (offline / live) |
| `tests/knowledge/test_agent_endpoint.py` | **Nuevo.** 14 tests del contrato HTTP |
| `tests/conftest.py` | `AGENT_CHECKPOINTS_DB=:memory:`, `LANGSMITH_TRACING=false` |
| `tests/test_api_characterization.py` | Las 2 rutas nuevas en el inventario de la API |
| `pyproject.toml`, `uv.lock`, `services/requirements.txt` | `langgraph`, `langgraph-checkpoint-sqlite` |
| `Dockerfile` | `RUN python -m data.pipelines.agent --check` |
| `.env.example` | `AGENT_CHECKPOINTS_DB`, `LANGSMITH_*` |
| `.gitignore` | `/data/agent/` |

---

## 20. Checklist del encargo

- [x] Rama `feature/langgraph-agent-base`.
- [x] Estado mínimo y explícito, sin historial (`AgentState`, 4 claves; test que lo fija).
- [x] Nodo que recibe la pregunta (`receive_question`).
- [x] Nodo `retrieve` que reutiliza `data/pipelines/rag.py` sin duplicarlo.
- [x] Nodo que genera con `generate_answer(question, context)` sobre el contexto ya recuperado.
- [x] Aristas con condiciones de salida explícitas (`valid`/`failed`, `retrieved`/`failed`), con
      efecto real (no buscar / no llamar al LLM).
- [x] Compilado antes de cualquier ejecución: tests, `docker build`, arranque de la API, `--check`.
- [x] Checkpointing en cada transición (`SqliteSaver`, `durability="sync"`).
- [x] Trace por corrida: nodos, orden, salida y duración de cada uno; consultable por `run_id`
      (`get_trace`, `GET /agent/runs/{id}`, `--trace`). LangSmith opcional.
- [x] ≥ 3 evals en `tests/pipelines/`, con un solo comando; uno de anclaje en la base de
      conocimiento (ventana de devolución → «30 días»).
- [x] `POST /agent/query` sin lógica de negocio, conviviendo con `/knowledge/query`.
- [x] Fallo en cualquier nodo → error claro (con nodo y `run_id`), nunca un stack trace.

---

## 21. Lecciones clave

1. **Orquestar no es reescribir.** Cada nodo es una línea que llama a una función que ya existía y
   ya tenía tests. El grafo añade estructura y visibilidad, no lógica nueva.
2. **El estado es un contrato.** Cada clave debe tener un productor y un consumidor claros. Si no
   sabes quién la lee, sobra.
3. **Las decisiones van en las aristas, el trabajo en los nodos.** Las funciones de ruta solo leen
   el estado y devuelven un nombre.
4. **Compilar es validar.** Cuanto antes se compile (test, build, arranque), antes aparece el error.
5. **Los fallos también son estado.** Capturarlos en el nodo y guardarlos hace que el trace cuente
   *dónde* falló; el detalle técnico va al log, el mensaje seguro al usuario.
6. **El checkpoint ES el trace.** No hace falta un sistema de logs aparte para saber qué hizo cada
   nodo: las fotos del estado ya lo cuentan.
7. **Un eval mide el sistema, un test mide el código.** Los evals usan los documentos y el modelo de
   embeddings reales; los tests de estructura usan dobles para ser rápidos y exactos.

---

## 22. Preguntas de repaso

1. ¿Qué diferencia hay entre `StateGraph` y el objeto que devuelve `compile()`? ¿Qué métodos tiene solo el segundo?
2. Nombra tres errores estructurales que `compile()` detecta. ¿En qué cuatro momentos se compila nuestro grafo?
3. ¿Por qué un nodo devuelve `{"context": …}` y no el estado completo? ¿Qué hace LangGraph con ese diccionario?
4. ¿Por qué `AgentState` no tiene una lista de mensajes? ¿En qué caso sí estaría justificado añadirla?
5. ¿Qué devuelve una función de ruta? ¿Para qué sirve el tercer argumento de `add_conditional_edges`?
6. ¿Por qué no hay una rama «sin contexto → respuesta fija»? ¿Qué regla del hito 24 lo impide?
7. ¿Qué es un `thread_id` y por qué usamos uno distinto en cada corrida?
8. ¿Cuántos checkpoints deja una corrida completa? ¿Y una con la pregunta vacía? Explica de dónde sale cada uno.
9. ¿Qué cambia `durability="sync"` respecto a `"async"` y `"exit"`?
10. ¿Cómo calcula `get_trace()` la duración de un nodo? ¿Qué limitación tiene esa medida?
11. Un usuario se queja de una respuesta incorrecta. ¿Qué miras en el trace para saber si el problema es de retrieval o de generación?
12. ¿Por qué el endpoint no valida la longitud de la pregunta con Pydantic, como hace `/knowledge/query`?
13. ¿Qué diferencia hay entre los modos offline y live de los evals? ¿Qué demuestra cada uno?
14. ¿Por qué `open_checkpointer()` usa `check_same_thread=False`?

---

## 23. Ejercicios para practicar

1. **Rompe la compilación a propósito**: cambia un destino del `path_map` por un nodo inexistente,
   ejecuta `--check` y los tests, y lee el mensaje. Deshaz el cambio.
2. **Añade un eval**: «¿Cuánto cuesta el almacenamiento en Zaragoza?» debe recuperar
   `storage-pricing` y el prompt debe contener «16 EUR por metro cúbico al mes».
3. **Nodo nuevo `check_context`** entre `retrieve` y `generate_answer` que solo registre en el
   estado `grounded: bool` (si hay chunks). ¿Qué tests cambian? ¿Merece la pena ampliar el estado?
4. **Reintento**: si `retrieve` falla con `knowledge_base_unavailable`, vuelve a intentarlo una vez
   antes de ir a `END`. Pista: una clave `retrieve_attempts` y una salida `retry` que apunte al propio
   nodo. Comprueba en el trace que aparecen dos pasos `retrieve`.
5. **Activa LangSmith** con una cuenta gratuita, lanza una pregunta y compara su panel con
   `GET /agent/runs/{id}`.
6. **Limpieza de checkpoints**: escribe un script que borre los hilos con checkpoints de hace más
   de N días (pista: `SqliteSaver.delete_thread(thread_id)` y la columna `checkpoint` / metadatos).
7. **Muestra el trace en el backoffice**: haz que la pantalla del asistente llame a `/agent/query`
   y enseñe, plegado, qué documentos se usaron.

---

## 24. Glosario

- **Arista (edge)**: conexión entre dos nodos. *Condicional* si el destino depende de una función de ruta.
- **Checkpoint**: foto del estado del grafo tras un paso, con metadatos y hora.
- **Checkpointer**: objeto que guarda y lee checkpoints (`InMemorySaver`, `SqliteSaver`, Postgres…).
- **Compilar**: validar la estructura del grafo y obtener un objeto ejecutable.
- **Decorador**: función que envuelve a otra para añadirle comportamiento (aquí, capturar fallos).
- **Durability**: cuándo se escriben los checkpoints (`sync`, `async`, `exit`).
- **Eval**: caso de prueba de un sistema con IA, con un criterio verificable sobre la salida o el trace.
- **LangGraph**: librería para construir procesos como grafos de estados con nodos, aristas y checkpoints.
- **LangSmith**: servicio web para visualizar traces de LangChain/LangGraph.
- **Nodo**: función que recibe el estado y devuelve los cambios que hace.
- **`path_map`**: diccionario «nombre de salida → nodo destino» de una arista condicional.
- **Reducer**: regla para combinar lo que devuelve un nodo con el estado (por defecto, sobrescribir).
- **`run_id`**: identificador de una corrida; aquí es también su `thread_id`.
- **`StateSnapshot`**: lo que devuelve `get_state_history()` por cada checkpoint (`values`, `next`, `tasks`, `created_at`…).
- **Super-step**: una vuelta del motor de LangGraph: ejecutar los nodos que tocan y aplicar sus cambios.
- **`thread_id`**: identificador del hilo al que pertenecen los checkpoints.
- **Trace**: registro de una corrida: qué nodos, en qué orden, qué produjo cada uno y cuánto tardó.
- **`TypedDict`**: diccionario de Python con claves y tipos declarados.
