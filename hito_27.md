# Hito 27 — Servidor MCP con OAuth: el Incidents Manager y el inventario para cualquier cliente

Este documento explica, paso a paso y sin dar nada por sabido, cómo se convirtieron las tools del
agente (hito 26) en un **servidor MCP independiente**, protegido con **OAuth 2.1** mediante **MCP Auth**
y **Logto**, y cómo el propio agente pasó a ser **un cliente más** de ese servidor. Como en los hitos
anteriores, está pensado para que **puedas rehacerlo tú**: qué es cada pieza, qué se decidió (y la
ventaja de cada elección), cómo se prueba, cómo leer lo que devuelve y qué falló por el camino.

- Punto de partida: [hito_26.md](hito_26.md) (las tools del agente y el enrutamiento RAG / tools).
- Rama: `feature/mcp-oauth-tools` (sale de `feature/agent-tools`).
- Código: [mcps/trackflow_mcp/](mcps/trackflow_mcp/) (catálogo de tools en su [README](mcps/trackflow_mcp/README.md)).

| Commit | Paso |
|---|---|
| `e83118b` | Pasos 1-9: el servidor MCP (tools, scopes, errores, MCP Auth, auditoría) y sus tests |
| `96db588` | Paso 10: el agente llama al servidor MCP con `langchain-mcp-adapters`; se elimina la lectura directa |
| `f1a4e30` | Configuración: `.env.example`, servicio `mcp` en docker-compose y `services/requirements.txt` |
| (este documento) | `hito_27.md` |

---

## Índice

1. [El encargo](#1-el-encargo)
2. [Qué es MCP y por qué un servidor aparte](#2-qué-es-mcp-y-por-qué-un-servidor-aparte)
3. [Las decisiones de diseño y la ventaja de cada una](#3-las-decisiones-de-diseño-y-la-ventaja-de-cada-una)
4. [Transporte: stdio o Streamable HTTP, y qué implica para la autenticación](#4-transporte-stdio-o-streamable-http-y-qué-implica-para-la-autenticación)
5. [OAuth para MCP, desde cero](#5-oauth-para-mcp-desde-cero)
6. [El proveedor: por qué Logto](#6-el-proveedor-por-qué-logto)
7. [Mapa del proyecto: qué va en cada archivo](#7-mapa-del-proyecto-qué-va-en-cada-archivo)
8. [Paso 1 — Rama y dependencias](#8-paso-1--rama-y-dependencias)
9. [Paso 2 — La configuración](#9-paso-2--la-configuración)
10. [Paso 3 — Scopes y mínimo privilegio](#10-paso-3--scopes-y-mínimo-privilegio)
11. [Paso 4 — Errores con código, en dos capas](#11-paso-4--errores-con-código-en-dos-capas)
12. [Paso 5 — El cliente de la API (y por qué no se reenvía el token)](#12-paso-5--el-cliente-de-la-api-y-por-qué-no-se-reenvía-el-token)
13. [Paso 6 — Las tools y el discovery](#13-paso-6--las-tools-y-el-discovery)
14. [Paso 7 — Inventario de solo lectura por diseño: tres capas](#14-paso-7--inventario-de-solo-lectura-por-diseño-tres-capas)
15. [Paso 8 — MCP Auth: metadata del recurso y validación del JWT](#15-paso-8--mcp-auth-metadata-del-recurso-y-validación-del-jwt)
16. [Paso 9 — El servidor: un único punto de control y la auditoría](#16-paso-9--el-servidor-un-único-punto-de-control-y-la-auditoría)
17. [Paso 10 — Migrar el agente a cliente MCP](#17-paso-10--migrar-el-agente-a-cliente-mcp)
18. [Paso 11 — Tests](#18-paso-11--tests)
19. [Configurar Logto Cloud, paso a paso](#19-configurar-logto-cloud-paso-a-paso)
20. [Probarlo en local con curl](#20-probarlo-en-local-con-curl)
21. [Validación con un cliente MCP externo desde GitHub Codespaces (lo haces tú)](#21-validación-con-un-cliente-mcp-externo-desde-github-codespaces-lo-haces-tú)
22. [Cómo interpretar las respuestas](#22-cómo-interpretar-las-respuestas)
23. [Cómo se comprobó](#23-cómo-se-comprobó)
24. [Errores y sorpresas por el camino](#24-errores-y-sorpresas-por-el-camino)
25. [Notas de seguridad para el PR](#25-notas-de-seguridad-para-el-pr)
26. [Lo que queda pendiente](#26-lo-que-queda-pendiente)
27. [Archivos creados y modificados](#27-archivos-creados-y-modificados)
28. [Checklist del encargo](#28-checklist-del-encargo)
29. [Lecciones clave](#29-lecciones-clave)
30. [Preguntas de repaso](#30-preguntas-de-repaso)
31. [Ejercicios para practicar](#31-ejercicios-para-practicar)
32. [Glosario](#32-glosario)

---

## 1. El encargo

El agente del hito 26 ya consulta el Incidents Manager y el inventario, pero lo hace **desde dentro
del grafo**: si mañana otro agente, otro equipo o un partner quiere lo mismo, tendría que reimplementar
esas llamadas. El Tech Lead pide exponerlas como un **servidor MCP independiente**, autenticado con
OAuth, para que cualquier cliente MCP autorizado pueda:

- **Gestionar tickets** del Incidents Manager: crear, actualizar el estado y consultar.
- **Consultar, nunca editar**, el inventario.

Con estas condiciones:

1. **Mínimo privilegio**: cada tool tiene solo los permisos que necesita (scopes).
2. **Discovery bien documentado**: un cliente debe entender qué puede y qué no puede hacer el servidor
   sin ayuda humana, como si tuviera un `--help`.
3. **OAuth con MCP Auth** (`mcpauth`), no con la autenticación integrada de FastMCP: Protected Resource
   Metadata, JWT bearer validado contra un proveedor OAuth 2.1 / OIDC y rechazo de lo no autenticado.
4. **Fidelidad a lo que ya existe**: los mismos nombres de campo, ids y valores de dominio que la API,
   y los cambios de estado **por el endpoint del ciclo de vida** `PATCH /api/incidents/{id}/status`.
5. **Inventario de solo lectura por diseño**: no basta con no implementar la escritura, el servidor
   tiene que **rechazar explícitamente** cualquier intento.
6. **Errores con código** (autenticación, autorización y validación) y **un log por invocación** (qué
   tool, qué cliente y qué resultado).
7. **Migración completa**: el agente debe dejar de llamar directamente al Incidents Manager y usar las
   tools del servidor MCP con `langchain-mcp-adapters`, **sin romper** el enrutamiento RAG / tools.
8. **Validación en MCP Playground** desde GitHub Codespaces (hecha con **MCP Inspector**, el cliente
   oficial, porque mcpsplayground.com no envía el token). Esa parte la haces tú, con la guía de la
   [sección 21](#21-validación-con-un-cliente-mcp-externo-desde-github-codespaces-lo-haces-tú).

---

## 2. Qué es MCP y por qué un servidor aparte

**MCP (Model Context Protocol)** es un protocolo abierto para que las aplicaciones de IA se conecten a
herramientas y datos de forma estándar. Funciona como un «USB para agentes»: un servidor MCP se escribe
una vez y lo usa cualquier cliente que hable MCP (Claude, un agente LangGraph, un IDE, Playground...).

Hay tres papeles:

```
   HOST (la aplicación: un chat, un IDE, nuestro agente)
     └── CLIENTE MCP  ──────── JSON-RPC 2.0 ────────►  SERVIDOR MCP  ──►  sistemas internos
         (uno por servidor)     (por stdio o HTTP)      (expone tools,      (la API de TrackFlow)
                                                         resources, prompts)
```

Un servidor MCP puede ofrecer tres cosas. Aquí solo usamos la primera:

| Primitiva | Qué es | Quién decide usarla |
|---|---|---|
| **Tools** | Funciones que el modelo puede invocar (`get_incident`, `create_incident`...) | El modelo |
| Resources | Datos para leer como contexto (un archivo, un registro) | La aplicación |
| Prompts | Plantillas de prompt reutilizables | El usuario |

Una conversación MCP son mensajes JSON-RPC. Los tres que importan en este hito son:

1. `initialize`: cliente y servidor se presentan. El servidor devuelve su nombre, sus capacidades y unas
   **instrucciones** (`instructions`): un texto libre para que el cliente sepa de qué va el servidor.
2. `tools/list`: el **discovery**. El servidor devuelve cada tool con su `name`, `title`, `description`,
   `inputSchema` (JSON Schema de los argumentos), `outputSchema` (JSON Schema del resultado) y
   `annotations` (pistas como «solo lectura» o «destructiva»).
3. `tools/call`: invocar una tool con argumentos. Devuelve `content` (texto para el modelo),
   `structuredContent` (el JSON que cumple el `outputSchema`) e `isError`.

**¿Por qué un servidor aparte y no seguir con las tools dentro del agente?** Las tools del hito 26 eran
funciones Python del propio agente. Solo las podía usar él. Un servidor MCP las convierte en un
**servicio con contrato público** (el discovery), con su propia **autenticación**, sus **permisos** y su
**auditoría**: cualquier cliente autorizado puede usarlas sin copiar código, y el equipo controla en un
único sitio quién puede hacer qué.

---

## 3. Las decisiones de diseño y la ventaja de cada una

Antes de escribir código se plantearon las decisiones con sus alternativas, y las elegiste tú. Esta
tabla recoge **qué se eligió y su ventaja clara** frente a las alternativas:

| | Decisión | Elegido | Ventaja clara de la elección | Alternativa descartada |
|---|---|---|---|---|
| A | Transporte | **Streamable HTTP** | Es el único transporte en el que el servidor puede ser un *resource server* OAuth (401 + metadata + JWT por petición) y atender a **muchos clientes remotos** a la vez, Playground incluido | stdio: solo un cliente local que arranca el servidor como subproceso, y sin OAuth |
| B | Proveedor OAuth | **Logto Cloud** | La configuración con **menos piezas que pueden fallar**: emisor público y fijo (funciona en Codespaces y Playground sin exponer nada más), RFC 8707 nativo (el token sale con `aud` = la URL del MCP sin mappers) y es el proveedor sobre el que está escrita la documentación de MCP Auth | Keycloak (autohospedado, pero con RFC 8707 experimental y el hostname delicado en Codespaces); Auth0 (exige activar un perfil de compatibilidad para `resource`) |
| C | Cómo llega el servidor a los datos | **HTTP contra la API de TrackFlow** | Los cambios de estado pasan **obligatoriamente** por `PATCH /api/incidents/{id}/status`, que valida el ciclo de vida, y el servidor es **independiente de verdad**: no conoce TinyDB ni Supabase, se despliega y escala aparte | Importar `store` / `inventory_service` en proceso (más rápido, pero se saltaría el endpoint del ciclo de vida y acoplaría el servidor a la API) |
| D | Diseño de las tools | **Una tool por acción** | Cada tool puede exigir **su propio scope** (mínimo privilegio real), su esquema es inequívoco y sus `annotations` dicen la verdad (lectura, escritura, destructiva) | Una tool `manage_incident(action=...)`: un esquema ambiguo y un único scope para todo |
| E | Inventario de solo lectura | **Tres capas que se suman** | **Defensa en profundidad**: aunque una capa fallara (un scope mal asignado, un bug), las otras dos impiden la escritura; y el rechazo es **explícito, descubrible y auditado** | Solo «no implementar» la escritura (el intento se ignoraría en silencio) |
| F | Migración del agente | **Mantener el grafo y cambiar solo la implementación de los nodos de tool** | El enrutador, las aristas, la ruta de recuperación, el trace y los **evals del hito 26 no cambian**, así que demuestran por sí solos que el enrutamiento sigue igual | Sustituir los nodos por un `ToolNode` con tool-calling del LLM (sería rediseñar el agente, no migrarlo) |

Además, durante la implementación salieron decisiones más pequeñas. Se tomaron con el criterio de las
anteriores:

| Decisión derivada | Elegido | Por qué |
|---|---|---|
| Sesiones HTTP | **Sin estado** (`stateless_http=True`) y respuestas JSON (`json_response=True`) | Cada petición trae y valida su propio token; no hay sesiones que guardar ni que repartir entre réplicas; `curl` y Playground funcionan sin SSE |
| ¿`tools/list` filtrado por scopes? | **No**: se listan todas y cada descripción dice su scope | Un cliente puede descubrir qué permiso le falta. El acceso se controla al **invocar**, no al listar |
| ¿Qué pasa con un argumento no declarado? | **Se rechaza** (`VALIDATION_ERROR`) y el schema lo anuncia (`additionalProperties: false`) | FastMCP lo ignoraba en silencio (ver [sorpresas](#24-errores-y-sorpresas-por-el-camino)) |
| Tipos de dominio | **Importados de los schemas de la API** | Los nombres y valores coinciden con la API **por construcción**, no por disciplina |
| Credenciales hacia la API | **Cuenta de servicio** del backoffice | La especificación de MCP prohíbe reenviar el token del cliente (*token passthrough*) |
| Scopes del agente | **Solo `incidents:read inventory:read`** | El agente solo lee: su token no podría escribir aunque alguien añadiera una llamada de escritura |

---

## 4. Transporte: stdio o Streamable HTTP, y qué implica para la autenticación

MCP define dos transportes estándar (un tercero, SSE, está obsoleto):

| | **stdio** | **Streamable HTTP** |
|---|---|---|
| Cómo funciona | El cliente **arranca** el servidor como subproceso y hablan por stdin/stdout | El servidor **escucha** en una URL; el cliente hace `POST` con cada mensaje JSON-RPC |
| Clientes | Uno: el que lo arrancó, en la misma máquina | Muchos, desde cualquier sitio con red |
| Autenticación | **Fuera de la especificación OAuth de MCP**: las credenciales van en variables de entorno del subproceso. Quien puede arrancarlo ya tiene acceso | **OAuth 2.1**: el servidor es un *resource server*, responde 401 con la dirección de su metadata y valida un Bearer token en cada petición |
| Despliegue | Junto al cliente (un IDE, una app de escritorio) | Como cualquier servicio web: contenedor, réplicas, balanceador |
| Cuándo | Herramientas personales y locales | Servidores compartidos por equipos, agentes y partners |

El encargo descarta stdio por sí solo: hay **varios clientes remotos** (el agente, Playground, futuros
partners) y se exige **OAuth**, que en MCP **solo existe sobre HTTP**.

Dentro de Streamable HTTP queda otra elección: **con estado** (el servidor guarda una sesión por cliente,
identificada con la cabecera `Mcp-Session-Id`) o **sin estado** (cada `POST` es independiente). Aquí se
eligió **sin estado** porque:

- cada petición trae su propio token y se valida **en cada llamada**, no solo al conectar;
- no hay sesiones que perder si el proceso se reinicia ni que compartir entre réplicas;
- nuestras tools no necesitan memoria entre llamadas (no hay notificaciones ni progreso).

---

## 5. OAuth para MCP, desde cero

### 5.1 Los papeles

| Papel OAuth | Aquí es | Qué hace |
|---|---|---|
| **Servidor de autorización** (AS) | **Logto** | Autentica a usuarios y máquinas y **emite y firma** los access tokens |
| **Servidor de recursos** (RS) | **Nuestro servidor MCP** | **Valida** los tokens y aplica los permisos. No emite tokens ni ve contraseñas |
| **Cliente** | El agente, Playground... | Pide un token al AS y lo envía al RS en `Authorization: Bearer <token>` |

MCP Auth (`mcpauth`) es la librería que convierte nuestro servidor en un **resource server** que cumple
la especificación de autorización de MCP.

### 5.2 El flujo completo

```
 Cliente MCP                        Servidor MCP                          Logto (AS)
     │ 1. POST /mcp  (sin token)          │                                   │
     │ ─────────────────────────────────► │                                   │
     │ 2. 401  WWW-Authenticate: Bearer resource_metadata=".../.well-known/oauth-protected-resource/mcp"
     │ ◄───────────────────────────────── │                                   │
     │ 3. GET /.well-known/oauth-protected-resource/mcp                       │
     │ ─────────────────────────────────► │                                   │
     │ 4. {resource, authorization_servers: [logto], scopes_supported}        │
     │ ◄───────────────────────────────── │                                   │
     │ 5. GET <logto>/.well-known/openid-configuration  (dónde está el token endpoint)
     │ ──────────────────────────────────────────────────────────────────────►│
     │ 6. POST token_endpoint   resource=<url del MCP>  scope=incidents:read ...
     │ ──────────────────────────────────────────────────────────────────────►│
     │ 7. access_token (JWT firmado: iss, aud, scope, exp...)                 │
     │ ◄──────────────────────────────────────────────────────────────────────│
     │ 8. POST /mcp  Authorization: Bearer <JWT>                              │
     │ ─────────────────────────────────► │ 9. ¿firma? (claves JWKS de Logto) ─►│
     │                                    │    ¿iss? ¿aud? ¿exp? ¿scope?      │
     │ 10. resultado de la tool (o 401 / INSUFFICIENT_SCOPE)                  │
     │ ◄───────────────────────────────── │                                   │
```

Los pasos 1 a 5 son el **discovery de autorización**: un cliente que no sabe nada del servidor averigua
solo a quién pedir el token y qué scopes existen. Es la misma idea que el discovery de tools, aplicada a
la seguridad.

### 5.3 El access token: un JWT

Un **JWT** (JSON Web Token) son tres trozos en Base64 separados por puntos: `cabecera.payload.firma`.
El payload de un token de Logto para nuestro agente se parece a esto:

```json
{
  "iss": "https://abc123.logto.app/oidc",          // quién lo emitió
  "aud": "https://<codespace>-8001.app.github.dev/mcp",  // PARA quién es (nuestro servidor)
  "sub": "m2m-app-id",                               // quién es el titular
  "client_id": "m2m-app-id",                         // qué aplicación lo pidió
  "scope": "incidents:read inventory:read",          // qué puede hacer
  "iat": 1765900000, "exp": 1765903600               // cuándo se emitió y cuándo caduca
}
```

La **firma** se hace con la clave **privada** de Logto, y cualquiera puede comprobarla con su clave
**pública**, que Logto publica en su **JWKS** (JSON Web Key Set). Esa es la razón de que el servidor MCP
pueda validar tokens **sin hablar con Logto en cada petición** y **sin conocer ningún secreto**.

> **Por qué no sirven los JWT de nuestra API.** La API firma con **HS256**, un algoritmo simétrico: la
> misma clave secreta sirve para firmar y para comprobar. Si el servidor MCP pudiera comprobar esos
> tokens, también podría **fabricarlos**. Además, la API no publica metadata OIDC, ni JWKS, ni scopes,
> ni un flujo para máquinas. Escribir un servidor de autorización propio es justo la pieza donde un
> error sale más caro; por eso se delega en Logto.

### 5.4 Las comprobaciones que hace el servidor, una a una

| Comprobación | Qué evita | Si falla |
|---|---|---|
| **Firma** (con el JWKS de Logto) | Tokens falsificados o modificados | 401 `invalid_token` |
| **Issuer** (`iss` = `MCP_AUTH_ISSUER`) | Tokens de otro proveedor | 401 `invalid_issuer` |
| **Audiencia** (`aud` = `MCP_RESOURCE_URL`) | Que un token emitido **para otro servicio** sirva aquí | 401 `invalid_audience` |
| **Caducidad** (`exp`) | Tokens robados usados indefinidamente | 401 `invalid_token` |
| **Scope** de la tool | Que un cliente de lectura escriba | `INSUFFICIENT_SCOPE` (resultado de tool) |

La de **audiencia** es la menos intuitiva y la más importante en MCP. Si el servidor aceptara cualquier
token válido de Logto, un token emitido para *otra* API de la empresa abriría también este servidor. Por
eso el cliente pide el token con `resource=<URL del MCP>` (**RFC 8707**, *Resource Indicators*) y el
servidor exige `aud` = su propia URL.

### 5.5 Los dos documentos de metadata

| Documento | Quién lo publica | Dónde | Qué dice |
|---|---|---|---|
| **Protected Resource Metadata** (RFC 9728) | Nuestro servidor MCP | `/.well-known/oauth-protected-resource/mcp` | «Soy el recurso X; mis tokens los emite Logto; acepto estos scopes» |
| **OpenID Provider Metadata** (OIDC Discovery) | Logto | `<issuer>/.well-known/openid-configuration` | «Mi token endpoint es este, mis claves (JWKS) están aquí...» |

¿Por qué `/mcp` al final de la ruta de la metadata? Porque el recurso es `https://host/mcp` y la RFC 9728
inserta `/.well-known/oauth-protected-resource` **entre el host y la ruta** del recurso.

### 5.6 Cómo consigue el token cada cliente

| Cliente | Flujo OAuth | Por qué |
|---|---|---|
| **El agente** | **client_credentials**: la aplicación envía su `client_id` y su `client_secret` y recibe un token | No hay ningún humano: es una máquina actuando por sí misma (M2M) |
| Un humano en una app (futuro) | **authorization code + PKCE**: el navegador abre el login de Logto y vuelve con un código que se canjea por un token | El token representa a **una persona**, con los permisos de su rol |
| **El cliente externo (MCP Inspector), en este hito** | Un token client_credentials de una app M2M «de pruebas», pegado como cabecera | Es lo más fiable para validar el servidor; el login interactivo depende de cómo registre su cliente cada herramienta (ver [pendiente](#26-lo-que-queda-pendiente)) |

### 5.7 «Token passthrough»: lo que el servidor NO hace

El servidor MCP tiene que llamar a la API de TrackFlow. La tentación sería reenviarle el token que le
llegó del cliente. La especificación de MCP **lo prohíbe** porque:

- ese token es **para el servidor MCP** (`aud` = su URL), no para la API;
- la API no sabría validarlo (es un JWT de Logto, y la API usa sus propios HS256);
- si la API aceptara tokens ajenos, se rompería la cadena de responsabilidades: ya no se sabría quién
  autorizó qué.

Por eso el servidor MCP usa **su propia identidad** ante la API: una **cuenta de servicio** del
backoffice ([sección 12](#12-paso-5--el-cliente-de-la-api-y-por-qué-no-se-reenvía-el-token)).

---

## 6. El proveedor: por qué Logto

Recordatorio de lo que tiene que ofrecer el proveedor en este proyecto, y cómo lo cumple Logto:

| # | Requisito | Logto |
|---|---|---|
| R1 | Metadata OIDC y JWKS con firma asimétrica | ✅ `https://<tenant>.logto.app/oidc/.well-known/openid-configuration` |
| R2 | Scopes propios | ✅ «Permissions» de un *API resource* |
| R3 | client_credentials para el agente | ✅ Aplicaciones *Machine-to-machine* con roles M2M |
| R4 | Audiencia = URL del MCP (RFC 8707) | ✅ Nativo: el *API identifier* **es** el `resource` y sale en `aud` |
| R5 | Clientes de terceros sin registro previo | ✅ Aplicaciones dinámicas (Client ID Metadata Documents) |
| R6 | Accesible desde Codespaces y Playground | ✅ Issuer público y fijo, sin exponer nada más |

Su único inconveniente práctico: el *API identifier* tiene que ser la URL pública del servidor, y **cada
Codespace tiene una URL distinta**. Si cambias de Codespace, hay que actualizar ese campo en Logto (y
`MCP_RESOURCE_URL`).

> El código **no depende de Logto**: `mcpauth` lee la metadata OIDC del issuer que le digas. Cambiar a
> Keycloak o Auth0 solo cambia variables de `.env`, siempre que el proveedor emita tokens con `aud` = la
> URL del recurso.

---

## 7. Mapa del proyecto: qué va en cada archivo

```
mcps/trackflow_mcp/
  __init__.py      índice de piezas
  __main__.py      `python -m mcps.trackflow_mcp`
  config.py        variables de entorno → Settings (falla al arrancar con un mensaje claro)
  scopes.py        los 3 scopes y la tabla tool → scopes (denegar por defecto)
  errors.py        ErrorCode, catálogo de errores y ToolFailure → CallToolResult(isError=True)
  api_client.py    TrackFlowApi: cuenta de servicio, incidencias e inventario (solo GET) por HTTP
  tools.py         las 7 tools: descripciones, esquemas, annotations e INSTRUCTIONS del servidor
  auth.py          MCP Auth: Protected Resource Metadata, middleware Bearer y ExposeAuthInfo
  server.py        TrackFlowMCP.call_tool (scopes, argumentos, errores, auditoría) y la app Starlette
  README.md        catálogo para quien use el servidor

data/pipelines/
  agent_mcp_client.py   NUEVO: token client_credentials + tools con langchain-mcp-adapters
  agent_tools.py        las 3 tools del agente: mismos contratos, ahora llaman al servidor MCP
  agent.py              solo cambia la documentación: el grafo es el mismo

tests/mcp_server/
  support.py            fixtures: servidor real en un puerto, API real detrás, «Logto» simulado
  test_mcp_server.py    OAuth, discovery, tools, scopes, solo lectura, API caída, auditoría
  test_mcp_units.py     cliente de la API, configuración, tabla de scopes, catálogo de errores
  test_agent_via_mcp.py el agente por MCP de punta a punta + client_credentials
```

Y lo que el servidor reutiliza **sin copiar**:

| Del proyecto | Para qué |
|---|---|
| `services/api/incident_models.py` | `IncidentRead`, `IncidentListItem` y los tipos `Status`, `Category`, `Origin`, `Branch` |
| `services/schemas.py` | `SKURead`, `Warehouse` y la categoría de inventario |
| `packages/shared/incident_model.py` | `STATUS_TRANSITIONS` (para describir el ciclo de vida) y los límites de longitud |

---

## 8. Paso 1 — Rama y dependencias

```bash
git switch -c feature/mcp-oauth-tools
uv add "mcp[cli]" "mcpauth==0.2.0b1" langchain-mcp-adapters
```

| Paquete | Para qué |
|---|---|
| `mcp` | El SDK oficial de Python. Incluye **FastMCP** (`mcp.server.fastmcp`) y el cliente (`mcp.client`) |
| `mcpauth` | MCP Auth: Protected Resource Metadata, validación del JWT y `WWW-Authenticate` |
| `langchain-mcp-adapters` | Convierte las tools de un servidor MCP en tools de LangChain para el agente |

**Ojo con `mcpauth`** (la primera sorpresa del hito): la última versión **estable**, la 0.1.1, **no
tiene modo resource server**. Solo sabe reenviar la metadata del servidor de autorización, que es el
modelo antiguo de la especificación. El modo que pide el encargo (`protected_resources=`,
`resource_metadata_router()`, `bearer_auth_middleware(..., resource=...)`) está en la **0.2.0b1**, una
beta. Por eso se fija la versión exacta. Así lo compruebas tú:

```bash
uv run python -c "import mcpauth, inspect; print('protected_resources' in inspect.signature(mcpauth.MCPAuth).parameters)"
# True con 0.2.0b1, False con 0.1.1
```

El backend de Docker no usa `uv.lock` directamente, sino `services/requirements.txt`. Hay que regenerarlo
o el agente del contenedor no tendría `langchain-mcp-adapters` ([sorpresa 10](#24-errores-y-sorpresas-por-el-camino)):

```bash
uv pip compile pyproject.toml --universal -o services/requirements.txt
```

---

## 9. Paso 2 — La configuración

[config.py](mcps/trackflow_mcp/config.py) lee el entorno y construye un `Settings` inmutable. Si falta algo,
**no arranca** y dice qué falta:

```
[mcp] Faltan variables de entorno del servidor MCP: MCP_AUTH_ISSUER, MCP_RESOURCE_URL, ...
```

| Variable | Qué es | Ejemplo |
|---|---|---|
| `MCP_AUTH_ISSUER` | El issuer de Logto | `https://abc123.logto.app/oidc` |
| `MCP_RESOURCE_URL` | La URL **pública** del endpoint MCP = el *API identifier* en Logto | `https://<codespace>-8001.app.github.dev/mcp` |
| `MCP_SERVICE_ACCOUNT_EMAIL` / `_PASSWORD` | La cuenta del backoffice con la que el servidor llama a la API | `mcp-service@trackflow.com` |
| `TRACKFLOW_API_URL` | La API | `http://localhost:8000` |
| `MCP_HOST` / `MCP_PORT` | Dónde escucha | `127.0.0.1` / `8001` |

Detalles que merece la pena imitar:

- `service_password` está declarado con `field(repr=False)`: si alguien hace `print(settings)` o lo
  registra en un log, la contraseña no aparece. Un test lo comprueba.
- `MCP_RESOURCE_URL` **debe llevar ruta** (`/mcp`). De ella sale la ruta del endpoint (`settings.mcp_path`)
  y la de la metadata. Si no la lleva, el arranque falla con un mensaje claro.
- Se normalizan las barras finales: `https://x/mcp/` y `https://x/mcp` serían audiencias distintas.

---

## 10. Paso 3 — Scopes y mínimo privilegio

[scopes.py](mcps/trackflow_mcp/scopes.py) es una tabla, a propósito:

```python
TOOL_SCOPES = {
    "get_incident":              ("incidents:read",),
    "list_incidents":            ("incidents:read",),
    "create_incident":           ("incidents:write",),
    "update_incident_status":    ("incidents:write",),
    "get_inventory_product":     ("inventory:read",),
    "search_inventory_products": ("inventory:read",),
    "modify_inventory":          (),     # decisión explícita: siempre INVENTORY_READ_ONLY
}
```

Tres ideas:

1. **Mínimo privilegio**: un token con `incidents:read` puede consultar tickets, pero no crearlos; uno con
   `inventory:read` no ve tickets. El agente recibe solo `incidents:read inventory:read`.
2. **Denegar por defecto**: `missing_scopes()` devuelve `None` para una tool que no esté en la tabla, y
   el servidor la rechaza. Si alguien registra una tool nueva y olvida declararle un scope, **nadie**
   puede invocarla, en vez de que pueda **todo el mundo**. Un test exige que la tabla y las tools
   registradas coincidan.
3. **No existe `inventory:write`**: no está en la tabla, ni en `scopes_supported` de la metadata, ni en
   Logto. No se puede conceder un permiso que no existe.

¿Por qué no usar `required_scopes` de MCP Auth? Porque ese parámetro se aplica **a todo el endpoint**
`/mcp`: exigiría los mismos scopes para listar tools que para crear un ticket. El mínimo privilegio
**por tool** tiene que comprobarse donde se sabe qué tool se invoca, en `call_tool`
([sección 16](#16-paso-9--el-servidor-un-único-punto-de-control-y-la-auditoría)).

¿Y por qué `modify_inventory` no exige ningún scope? Para que el motivo del rechazo sea el verdadero.
Si exigiera `inventory:write`, un cliente recibiría «te falta un permiso» y pensaría que con otro token
podría. La respuesta correcta es «el inventario no se modifica por aquí, con ningún token».

---

## 11. Paso 4 — Errores con código, en dos capas

Un fallo puede ocurrir **antes** de llegar a MCP (en HTTP) o **dentro** de una tool. Cada uno sale por
su capa, con un código estable ([errors.py](mcps/trackflow_mcp/errors.py)):

**Capa HTTP (la responde MCP Auth).** Siempre 401, con una cabecera que dice dónde está la metadata:

```
HTTP/1.1 401 Unauthorized
WWW-Authenticate: Bearer error="missing_auth_header", error_description="Missing `Authorization` header. Please provide a valid bearer token.", resource_metadata="https://.../.well-known/oauth-protected-resource/mcp"

{"error":"missing_auth_header","error_description":"Missing `Authorization` header. Please provide a valid bearer token."}
```

| `error` | Cuándo |
|---|---|
| `missing_auth_header` | Sin cabecera `Authorization` |
| `invalid_auth_header_format`, `missing_bearer_token` | Cabecera mal formada |
| `invalid_token`, `token_verification_failed` | Firma mala, caducado o un JWT corrupto |
| `invalid_issuer` | No lo emitió nuestro Logto |
| `invalid_audience` | Es para otro recurso |

**Capa de tool (la responde nuestro servidor).** El token es válido y la petición MCP llega. La respuesta
es un resultado normal de `tools/call` con `isError: true`, y el JSON del error va en el texto y en
`structuredContent`:

```json
{"error": {"code": "INSUFFICIENT_SCOPE",
           "message": "El token no tiene el scope incidents:write que exige «create_incident».",
           "required_scopes": ["incidents:write"]}}
```

| `code` | Cuándo |
|---|---|
| `INSUFFICIENT_SCOPE` | Al token le falta el scope de esa tool |
| `VALIDATION_ERROR` | Tipo o valor no válido, o argumento no declarado (`details` dice qué campo) |
| `INVALID_TRANSITION` | Cambio de estado fuera del ciclo de vida |
| `NOT_FOUND` | No existe el ticket o el SKU |
| `INVENTORY_READ_ONLY` | Cualquier intento de modificar el inventario |
| `UNKNOWN_TOOL` | La tool no existe |
| `UPSTREAM_UNAVAILABLE` | La API de TrackFlow no respondió (o devolvió un 5xx) |
| `UPSTREAM_AUTH_FAILED` | La cuenta de servicio no puede iniciar sesión en la API |
| `INTERNAL_ERROR` | Fallo inesperado; el detalle solo va al log |

**¿Por qué los errores de tool no son errores de protocolo** (los `-32xxx` de JSON-RPC)? Porque la
especificación de MCP distingue los dos casos: un error de protocolo significa «no entendí tu mensaje»;
un `isError` significa «entendí tu petición, pero la tool no pudo hacerla». En el segundo caso el
cliente, y sobre todo **el LLM**, pueden leer el código y **corregir la llamada** (otro estado, otro
argumento, otro token). Un test exige que cada código esté también en las `instructions` del servidor.

---

## 12. Paso 5 — El cliente de la API (y por qué no se reenvía el token)

[api_client.py](mcps/trackflow_mcp/api_client.py) es **el único camino** del servidor MCP hacia los datos.

```
servidor MCP ──POST /auth/login (cuenta de servicio)──► API   → JWT de la API (HS256), en caché
             ──GET  /api/incidents/{id}       + Bearer─► API
             ──POST /api/incidents            + Bearer─► API
             ──PATCH /api/incidents/{id}/status + Bearer► API   ← el endpoint del CICLO DE VIDA
             ──GET  /inventory/products[/{id}] + Bearer─► API   ← inventario: solo GET
```

Lo que hace por ti:

- **Inicia sesión una vez** y guarda el JWT de la API hasta un minuto antes de que caduque. Un
  `asyncio.Lock` evita que dos tools simultáneas hagan dos logins.
- Si la API responde 401 a mitad (el JWT caducó antes de lo previsto), **renueva y repite una vez**.
- **Traduce** cada respuesta de la API a un código estable:

| La API responde | El cliente MCP recibe |
|---|---|
| 2xx | el JSON, que la tool valida con el schema de la API |
| 404 | `NOT_FOUND` |
| 400 con un error `invalid_transition` | `INVALID_TRANSITION` (con el mensaje de la API, que dice a qué estados se puede ir) |
| 400 con `errors: [{field, code, message}]` | `VALIDATION_ERROR` con esos `details`, tal cual |
| 401 en `/auth/login` | `UPSTREAM_AUTH_FAILED` |
| red caída, timeout o 5xx | `UPSTREAM_UNAVAILABLE` |

¿Por qué **una cuenta de servicio** y no el token del cliente? Lo vimos en [5.7](#57-token-passthrough-lo-que-el-servidor-no-hace).
La consecuencia práctica: en la API todas las acciones del servidor MCP aparecen como hechas por la cuenta
de servicio; **quién** las pidió de verdad queda en el log de auditoría del servidor MCP (el `client_id`
de Logto). Usa para ella un usuario normal (`role: user`), no un admin: las rutas de incidencias e
inventario no necesitan más.

---

## 13. Paso 6 — Las tools y el discovery

[tools.py](mcps/trackflow_mcp/tools.py) registra 7 tools con `@mcp.tool(...)`. Así se escribe una:

```python
@mcp.tool(
    name="update_incident_status",
    title="Cambiar el estado de una incidencia",
    structured_output=True,
    annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=False, openWorldHint=False),
    description=(
        "Avanza el estado de una incidencia por su CICLO DE VIDA (PATCH /api/incidents/{id}/status). "
        "Transiciones permitidas: open → in_progress, discarded; in_progress → resolved, discarded; ...\n"
        "Scope: incidents:write. Errores: NOT_FOUND, INVALID_TRANSITION, VALIDATION_ERROR.\n"
        "Solo cambia el estado: no edita título, descripción ni otros campos."
    ),
)
async def update_incident_status(
    incident_id: Annotated[int, Field(ge=1, description="Id numérico de la incidencia.")],
    status: Annotated[Status, Field(description="Estado nuevo.")],
) -> IncidentRead:
    return IncidentRead.model_validate(await api.update_incident_status(incident_id, status))
```

FastMCP genera el discovery **a partir de la firma**:

- `inputSchema`: de los parámetros. `Status` es un `Literal[...]` importado de la API, así que el schema
  sale con `"enum": ["open", "in_progress", "resolved", "discarded"]`. `Field(ge=1, description=...)` se
  convierte en `"minimum": 1` y en la descripción del campo.
- `outputSchema`: del tipo de retorno (`IncidentRead`, el `response_model` de la API).

Qué debe contar una buena descripción para que un agente **sin contexto humano** la use bien:

1. **Qué hace**, en una frase.
2. **Qué scope exige** (un test exige que la frase `Scope: <scope>` aparezca).
3. **Qué devuelve** y qué significan los campos no obvios (`current_stock` frente a `stock_by_warehouse`).
4. **Qué errores** puede dar y qué significan.
5. **Cuándo NO usarla** y cuál usar en su lugar («para buscar por filtros usa list_incidents»).
6. **Las reglas de negocio** que no caben en un schema (las transiciones de estado, que los estados
   finales no se deshacen, que `create_incident` no es idempotente).

Las **annotations** son pistas para el cliente: por ejemplo, un cliente puede pedir confirmación al
usuario antes de una tool `destructiveHint=True`. Aquí:

| Tool | readOnly | destructive | idempotent |
|---|---|---|---|
| `get_incident`, `list_incidents`, `get_inventory_product`, `search_inventory_products` | ✅ | — | ✅ |
| `create_incident` | — | — | — (dos llamadas = dos tickets) |
| `update_incident_status` | — | ✅ (los estados finales no se deshacen) | — (repetirla da INVALID_TRANSITION) |
| `modify_inventory` | ✅ (no cambia nada nunca) | — | ✅ |

Y antes de las tools, el servidor se presenta en `initialize` con sus **`instructions`**: un resumen de
los dos sistemas, el ciclo de vida, los scopes, que el inventario es de solo lectura y el catálogo de
códigos de error. Es lo primero que lee un agente.

Para ver el discovery completo sin arrancar el servidor ni pedir un token:

```bash
uv run python -m mcps.trackflow_mcp --list-tools
```

Dos decisiones de dominio que conviene conocer:

- `create_incident` **no acepta `status`**: un ticket nuevo nace siempre `open`, y el estado solo avanza
  por `update_incident_status`. Así el ciclo de vida tiene una única puerta.
- `list_incidents` filtra por **una** sede por llamada, como `GET /api/incidents`. Para «Zaragoza» (dos
  sedes) el cliente hace dos llamadas; la descripción lo dice.

---

## 14. Paso 7 — Inventario de solo lectura por diseño: tres capas

«No implementar la escritura» no basta: si un cliente envía `{"sku_id": 1, "current_stock": 0}` a una
tool de lectura y el servidor **ignora** el campo, el cliente cree que algo pasó. El servidor tiene que
**decir que no**. Tres capas independientes:

```
  intento de escritura
        │
  Capa 1 — Scopes        no existe inventory:write (ni en Logto, ni en la metadata, ni en la tabla)
        │
  Capa 2 — La tool       modify_inventory → SIEMPRE INVENTORY_READ_ONLY (con cualquier token)
        │                campos de escritura (quantity, current_stock, operation...) en una tool de
        │                inventario → INVENTORY_READ_ONLY, con el campo en details
        │
  Capa 3 — El transporte api_client.py solo tiene GET hacia /inventory; un test recorre el código
                         y falla si aparece cualquier otro método hacia /inventory
```

- **Capa 1** hace imposible **conceder** el permiso.
- **Capa 2** hace el rechazo **explícito y descubrible**: `modify_inventory` aparece en `tools/list` con
  el título «Modificar inventario (NO PERMITIDO)», así que un agente ve en el discovery que esa puerta
  existe y está cerrada, en vez de buscarla por otro lado. Los campos de escritura salen de los que la
  API ya rechaza en [services/direct_stock_edit.py](services/direct_stock_edit.py), y un test comprueba
  que no se desincronizan.
- **Capa 3** protege incluso de un error de programación: aunque alguien añadiera una tool de escritura
  y le diera un scope, el cliente HTTP no tiene ningún método de escritura hacia `/inventory`.

Cada intento rechazado deja **dos** líneas de log: la de auditoría normal y
`mcp_inventory_write_rejected`, con los **nombres** de los argumentos (nunca sus valores).

---

## 15. Paso 8 — MCP Auth: metadata del recurso y validación del JWT

[auth.py](mcps/trackflow_mcp/auth.py), en tres piezas:

**1. La configuración del recurso.**

```python
auth_server = fetch_server_config(settings.issuer, type=AuthServerType.OIDC)   # lee la metadata de Logto
mcp_auth = MCPAuth(protected_resources=ResourceServerConfig(metadata=ResourceServerMetadata(
    resource=settings.resource_url,               # la URL pública del endpoint MCP
    authorization_servers=[auth_server],          # quién emite los tokens
    scopes_supported=["incidents:read", "incidents:write", "inventory:read"],
    bearer_methods_supported=["header"],          # el token solo en la cabecera, nunca en la URL
    resource_name="TrackFlow MCP — Incidents Manager e inventario (solo lectura)",
)))
```

`fetch_server_config` descarga `<issuer>/.well-known/openid-configuration` **al arrancar**. Si el issuer
está mal escrito o Logto no responde, el servidor **no arranca** y lo dice. Sin esa metadata no hay
`jwks_uri` y no se podría validar ningún token.

**2. Las rutas de metadata:** `mcp_auth.resource_metadata_router()` crea
`GET /.well-known/oauth-protected-resource/mcp`.

**3. El middleware Bearer:**

```python
Bearer = mcp_auth.bearer_auth_middleware("jwt", resource=settings.resource_url, audience=settings.resource_url)
```

Va **delante** del endpoint `/mcp`: comprueba firma, issuer, audiencia y caducidad, y si algo falla
responde 401 **antes** de que la petición llegue a MCP. Por eso, sin un token válido, no se puede **ni
listar** tools.

**La pieza no obvia: `ExposeAuthInfo`.** MCP Auth guarda el token validado (`AuthInfo`: `client_id`,
`subject`, `scopes`...) en una `ContextVar`. Pero el SDK de MCP ejecuta las tools en **tareas asyncio
propias**, que no siempre heredan el contexto de la petición HTTP actual. Leer esa `ContextVar` dentro
de la tool podría devolver el token de **otra** petición, o ninguno. Por eso un middleware minúsculo,
colocado **dentro** del de MCP Auth, copia el `AuthInfo` al `scope` ASGI de la petición:

```python
scope.setdefault("state", {})["mcp_auth_info"] = self.mcp_auth.auth_info
```

Y el `scope` sí viaja con cada mensaje MCP (`ctx.request_context.request`). Un test lo demuestra: con
tokens de scopes distintos en peticiones seguidas, cada llamada se autoriza con el **suyo**.

---

## 16. Paso 9 — El servidor: un único punto de control y la auditoría

[server.py](mcps/trackflow_mcp/server.py) define `TrackFlowMCP`, una subclase de `FastMCP` que
sobrescribe **un** método, `call_tool`. Por él pasan todas las invocaciones:

```
tools/call(name, arguments)
  1. ¿existe la tool?                                  no → UNKNOWN_TOOL
  2. ¿el token trae su scope? (scopes.py)              no → INSUFFICIENT_SCOPE (+ required_scopes)
  3. ¿argumentos no declarados?   de escritura en inventario → INVENTORY_READ_ONLY
                                  en otro caso              → VALIDATION_ERROR (unknown_argument)
  4. ¿tipos y valores válidos? (el modelo de argumentos de FastMCP) no → VALIDATION_ERROR (field, code)
  5. ejecutar la tool → API de TrackFlow  (NOT_FOUND, INVALID_TRANSITION, UPSTREAM_*...)
  6. auditoría: SIEMPRE, vaya bien o mal
```

¿Por qué en un solo sitio y no en cada tool? Porque es **imposible olvidarlo**: una tool nueva hereda
los scopes, la validación, el formato de error y el log sin escribir nada. Las tools se quedan en lo que
son: traducir argumentos a una llamada a la API.

Los pasos 3 y 4 existen porque FastMCP, por defecto, **ignora** los argumentos que no conoce y, cuando
algo falla, devuelve un texto genérico (`"Error executing tool ..."`). El servidor valida antes con el
mismo modelo de argumentos que usaría FastMCP, pero devuelve el error con estructura.

**La auditoría** (logger `mcp.trackflow.audit`). Una línea por invocación:

```
mcp_tool_call tool=create_incident client=playground-app subject=playground-app scopes=incidents:read incidents:write inventory:read outcome=ok code=- duration_ms=41.2
mcp_tool_call tool=create_incident client=agent-m2m subject=agent-m2m scopes=incidents:read outcome=rejected code=INSUFFICIENT_SCOPE duration_ms=0.3
mcp_inventory_write_rejected tool=modify_inventory client=curious-app arguments=['changes']
```

- `client`: el `client_id` de la aplicación en Logto. Responde a «**qué cliente**».
- `outcome`: `ok`, `rejected` (scope, solo lectura, tool desconocida) o `error` (validación, API...).
- `code`: el código de error, o `-` si fue bien.
- **Nunca** se registran el token ni los valores de los argumentos (pueden llevar datos personales).

**La app Starlette** (`create_app`) monta:

```
GET  /.well-known/oauth-protected-resource/mcp   pública (MCP Auth)
POST /mcp      CORS → Bearer (MCP Auth) → ExposeAuthInfo → Streamable HTTP (FastMCP)
GET  /health   pública
```

Con dos detalles de despliegue:

- **CORS**: si un cliente corre **en el navegador** (Playground), el navegador exige cabeceras CORS. Por
  defecto se permite cualquier origen (`MCP_CORS_ORIGINS=*`). Es razonable porque el token va en una
  **cabecera** que el cliente pone a propósito, no en una cookie que el navegador añada sola.
- **Protección DNS rebinding** (comprobar las cabeceras `Host` y `Origin`): FastMCP la activa sola cuando
  escucha en `127.0.0.1`, con una lista que solo admite `localhost`. Detrás del proxy de Codespaces eso
  podría rechazar peticiones legítimas, así que se configura de forma explícita: desactivada por
  defecto (el Bearer obligatorio ya impide el ataque) y activable con `MCP_ALLOWED_HOSTS` /
  `MCP_ALLOWED_ORIGINS`.

---

## 17. Paso 10 — Migrar el agente a cliente MCP

### Antes y después

```
HITO 26                                              HITO 27
route_question ─► get_incident ─┐                    route_question ─► get_incident ─┐   (mismo grafo,
              ─► list_incidents ┤                                  ─► list_incidents ┤    mismas aristas,
              ─► get_product_stock                                 ─► get_product_stock   mismo fallback)
                     │                                                   │
              agent_tools (en proceso)                            agent_tools
                     │                                                   │
          store.get_incident_by_id()                         agent_mcp_client.call_tool()
          inventory_service.list_skus()                              │  token client_credentials (Logto)
                     │                                               │  langchain-mcp-adapters
                TinyDB / Supabase                              servidor MCP ──► API ──► TinyDB / Supabase
```

### Qué cambió y qué no

| | Cambió | No cambió |
|---|---|---|
| `agent.py` | Solo la documentación | Nodos, aristas, enrutador, `tool_fallback`, trace |
| `agent_tools.py` | El **cuerpo** de las 3 tools: ahora llaman a una tool MCP | Nombres, contratos de entrada y salida, `ToolResult`, timeout de 4 s |
| Lectura en proceso | **Eliminada** (`_read_incident`, `_read_all_incidents`, `_read_products`, `READ_ONLY_FUNCTIONS`) | — |

Correspondencia entre las tools del agente y las del servidor:

| Nodo del agente | Tool MCP | Nota |
|---|---|---|
| `get_incident` | `get_incident` | `NOT_FOUND` → `status="not_found"` |
| `list_incidents` | `list_incidents` | Una llamada **por sede** (Zaragoza = 2), y se suman: las sedes no se solapan |
| `get_product_stock` | `search_inventory_products` | `matches == 0` → `not_found` |

Cualquier otro fallo (servidor caído, 401, `UPSTREAM_UNAVAILABLE`, `INSUFFICIENT_SCOPE`) se convierte en
`status="unavailable"`, y el grafo sigue por `tool_fallback` como en el hito 26: «No pude confirmar...».

### `agent_mcp_client.py`, por partes

**1. El token** (`ClientCredentialsAuth`, un `httpx.Auth`):

```
POST <token_endpoint de Logto>
Authorization: Basic base64(AGENT_MCP_CLIENT_ID:AGENT_MCP_CLIENT_SECRET)
grant_type=client_credentials&resource=<MCP_RESOURCE_URL>&scope=incidents:read inventory:read
```

- El `token_endpoint` se descubre una vez en la metadata OIDC del issuer.
- El token se guarda hasta 60 s antes de caducar y se comparte entre corridas (con un `threading.Lock`).
- Si el servidor MCP responde 401, se pide uno nuevo y se repite una vez.
- `resource` es lo que hace que Logto emita el token **para** el servidor MCP.

**2. Las tools** (`langchain-mcp-adapters`):

```python
client = MultiServerMCPClient({"trackflow": {"transport": "streamable_http", "url": server_url(), "auth": auth}})
tools = {tool.name: tool for tool in await client.get_tools()}     # tools/list, una vez por proceso
message = await tools["get_incident"].ainvoke({"type": "tool_call", "name": "get_incident",
                                                "args": {"incident_id": 42}, "id": "..."})
message.status            # "error" si el servidor devolvió isError
message.artifact          # {"structured_content": {...}}: el JSON que cumple el outputSchema
```

Invocar la tool con un **ToolCall** (y no con un diccionario de argumentos) devuelve un `ToolMessage`
completo: así se separan el resultado estructurado (`artifact`) y el error (`status == "error"`, con
nuestro JSON en `content`).

**3. Síncrono por fuera.** Los nodos del grafo son síncronos y las tools de MCP son asíncronas.
`call_tool()` abre su propio bucle con `asyncio.run(...)`. Es seguro porque `agent_tools` ya ejecuta cada
llamada **en un hilo** con timeout, y en ese hilo no hay otro bucle corriendo.

**4. `AGENT_MCP_URL` frente a `MCP_RESOURCE_URL`.** La primera es **por dónde se llega** (dentro de
Docker, `http://mcp:8001/mcp`); la segunda es **para quién es el token** (la URL pública). Pueden ser
distintas: el servidor valida `aud` contra su recurso, no contra la dirección por la que entró la
petición.

### «El agente no debe tener dos caminos»

Dos tests lo garantizan:

- `test_the_agent_has_no_other_path_to_the_services`: recorre `agent.py`, `agent_tools.py`,
  `agent_router.py` y `agent_mcp_client.py` y falla si alguno importa `services.api.store`,
  `services.inventory_service`, `services.database` o `services.api.incident_service`.
- `test_the_tools_only_call_read_only_mcp_tools`: el agente solo invoca `get_incident`, `list_incidents`
  y `search_inventory_products`.

Y aunque alguien se los saltara, el token del agente **no trae `incidents:write`**:
`test_the_agent_token_cannot_write` lo demuestra con el servidor real.

---

## 18. Paso 11 — Tests

```bash
uv run python -m pytest tests/mcp_server -v                                  # servidor y agente por MCP
uv run python -m pytest tests/pipelines tests/knowledge/test_agent_endpoint.py -v   # agente y evals
```

**Cómo se montan** ([support.py](tests/mcp_server/support.py)), lo más real posible:

| Pieza | En los tests |
|---|---|
| Servidor MCP | **Real**: `uvicorn` en un hilo, escuchando en un puerto libre de `127.0.0.1` |
| API de TrackFlow | **Real** (`services.api.main.app`), llamada por HTTP con `httpx.ASGITransport`, con TinyDB de pruebas y el inventario en SQLite en memoria |
| Cuenta de servicio | **Real**: un usuario creado con `user_service.create_user` que hace login de verdad |
| Logto | **Simulado**: el test genera una clave RSA, firma los tokens con ella y sirve su clave pública como JWKS (parcheando `PyJWKClient.fetch_data`). MCP Auth los valida exactamente igual que los de Logto |
| Cliente MCP | **Real**: el `ClientSession` del SDK, y `langchain-mcp-adapters` para el agente |

`RecordingTransport` apunta cada petición que llega a la API. Así un test puede afirmar que
`update_incident_status` hizo `PATCH /api/incidents/{id}/status` o que nunca llegó a `/inventory` un
método distinto de GET. Con `down = True` simula que la API está caída.

**Qué se prueba**:

| Grupo | Ejemplos |
|---|---|
| OAuth | Metadata pública y correcta; 401 sin token, con firma falsa, caducado, con otra audiencia o con otro issuer; la cabecera `WWW-Authenticate` apunta a la metadata |
| Discovery | Las 7 tools con título, descripción (con su scope), esquemas, descripción por campo, annotations y `additionalProperties: false`; los enums son los de la API |
| Incidents Manager | Flujo completo: crear → consultar → listar → `in_progress` → `resolved`, por el PATCH del ciclo de vida; `INVALID_TRANSITION`; `NOT_FOUND`; validación |
| Mínimo privilegio | Cada tool exige su scope, y el rechazo ocurre **antes** de llamar a la API |
| Solo lectura | `modify_inventory` y los campos de escritura → `INVENTORY_READ_ONLY` **con todos los scopes**, y el stock no cambia |
| Auditoría | Una línea por invocación con tool, cliente, resultado y código |
| Agente | Las 3 tools por MCP, Zaragoza con dos llamadas, API caída → `unavailable`, servidor inalcanzable → `unavailable`, token del agente sin escritura, grafo completo con auditoría `client=agent-m2m` |
| Evals del hito 26 | **Los mismos 8 casos**, ahora con las tools por el servidor MCP real: enrutamiento RAG / tool / ambos y ruta de recuperación |

---

## 19. Configurar Logto Cloud, paso a paso

> Los nombres exactos de los menús pueden cambiar un poco entre versiones de la consola de Logto; los
> conceptos (API resource, permissions, roles M2M, aplicaciones M2M) son estables.

**0. Antes de empezar, decide la URL pública del servidor MCP.** En Codespaces se calcula sola. En una
terminal del Codespace:

```bash
echo "https://${CODESPACE_NAME}-8001.${GITHUB_CODESPACES_PORT_FORWARDING_DOMAIN}/mcp"
# p. ej. https://ubiquitous-space-guide-x5v7-8001.app.github.dev/mcp
```

Esa es tu `MCP_RESOURCE_URL`, y la vas a pegar **tal cual** en Logto.

**1. Crea una cuenta y un tenant.** Entra en <https://cloud.logto.io>, regístrate y crea un tenant de
desarrollo (gratuito).

**2. Crea el API resource** (Logto lo llama *API resources*):

- *API name*: `TrackFlow MCP`.
- *API identifier*: tu `MCP_RESOURCE_URL`, **idéntica**, sin barra final. Este valor será la `aud` de
  los tokens.
- En la pestaña **Permissions**, crea los tres scopes, con una descripción cada uno:
  - `incidents:read`: consultar tickets del Incidents Manager.
  - `incidents:write`: crear tickets y cambiar su estado.
  - `inventory:read`: consultar el inventario.
- **No** crees `inventory:write`.

**3. Crea dos roles de tipo *Machine-to-machine*** (en *Roles*):

| Rol | Permisos (del API resource TrackFlow MCP) | Para qué |
|---|---|---|
| `trackflow-agent` | `incidents:read`, `inventory:read` | El agente LangGraph |
| `trackflow-mcp-tester` | `incidents:read`, `incidents:write`, `inventory:read` | Probar todas las tools en Playground |

**4. Crea dos aplicaciones *Machine-to-machine*** (en *Applications*) y asigna a cada una su rol:

| Aplicación | Rol | Variables que salen de ella |
|---|---|---|
| `TrackFlow Agent` | `trackflow-agent` | `AGENT_MCP_CLIENT_ID` (App ID) y `AGENT_MCP_CLIENT_SECRET` (App secret) |
| `MCP Playground tester` | `trackflow-mcp-tester` | Solo para pedir tokens de prueba (no van al `.env`) |

**5. Copia el issuer.** En la ficha de cualquier aplicación, en la sección de endpoints, está el
*Issuer endpoint* (`https://<tenant>.logto.app/oidc`). Es tu `MCP_AUTH_ISSUER`. Compruébalo:

```bash
curl -s https://<tenant>.logto.app/oidc/.well-known/openid-configuration | python -m json.tool | head
# debe mostrar "issuer", "token_endpoint" y "jwks_uri"
```

**6. Pide un token de prueba** (con la app *MCP Playground tester*):

```bash
export LOGTO=https://<tenant>.logto.app
export RESOURCE=https://<codespace>-8001.app.github.dev/mcp
curl -s -u "<APP_ID>:<APP_SECRET>" "$LOGTO/oidc/token" \
  -d grant_type=client_credentials \
  -d resource="$RESOURCE" \
  -d scope="incidents:read incidents:write inventory:read"
# {"access_token":"eyJ...","expires_in":3600,"token_type":"Bearer", ...}
```

Pega el `access_token` en <https://jwt.io> (es un token de prueba, no un secreto de producción) y
comprueba `iss`, `aud` (tu `RESOURCE`) y `scope`. Si `aud` no es tu URL, el servidor responderá
`invalid_audience`: revisa que el `resource` del curl y el *API identifier* sean idénticos.

---

## 20. Probarlo en local con curl

**1. El `.env`** (además de lo de hitos anteriores):

```bash
MCP_AUTH_ISSUER=https://<tenant>.logto.app/oidc
MCP_RESOURCE_URL=https://<codespace>-8001.app.github.dev/mcp
MCP_SERVICE_ACCOUNT_EMAIL=mcp-service@trackflow.com
MCP_SERVICE_ACCOUNT_PASSWORD=<una contraseña larga>
AGENT_MCP_URL=http://localhost:8001/mcp
AGENT_MCP_CLIENT_ID=<App ID de TrackFlow Agent>
AGENT_MCP_CLIENT_SECRET=<App secret de TrackFlow Agent>
```

**2. Arranca la API y crea la cuenta de servicio** (una sola vez; un usuario normal, no admin):

```bash
uv run uvicorn services.api.main:app --port 8000          # terminal 1 (o docker compose up)
curl -s -X POST localhost:8000/users -H "Content-Type: application/json" \
  -d '{"email":"mcp-service@trackflow.com","password":"<la del .env>","name":"Servidor MCP"}'
```

**3. Arranca el servidor MCP:**

```bash
uv run python -m mcps.trackflow_mcp                       # terminal 2
# o todo con Docker:  docker compose --profile mcp up --build
```

**4. Compruébalo:**

```bash
MCP=http://localhost:8001
H='-H Content-Type:application/json -H Accept:application/json,text/event-stream'

curl -s $MCP/health                                                      # {"status":"ok","server":"trackflow"}
curl -s $MCP/.well-known/oauth-protected-resource/mcp | python -m json.tool   # la metadata
curl -si -X POST $MCP/mcp $H -d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}' | head -3   # 401

TOKEN=<access_token del paso 6 de Logto>
curl -s -X POST $MCP/mcp $H -H "Authorization: Bearer $TOKEN" \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}' | python -m json.tool | head -30
curl -s -X POST $MCP/mcp $H -H "Authorization: Bearer $TOKEN" \
  -d '{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"search_inventory_products","arguments":{"query":"zapatilla"}}}'
```

Al ser un servidor **sin estado**, puedes llamar a `tools/list` o `tools/call` directamente, sin
`initialize`. Sin la cabecera `Accept: application/json, text/event-stream`, el SDK responde `406 Not
Acceptable`.

**5. El agente por MCP.** Con la API reiniciada para que lea el `.env`:

```bash
TOKEN_API=$(curl -s -X POST localhost:8000/auth/login -H "Content-Type: application/json" \
  -d '{"email":"<tu usuario>","password":"<tu contraseña>"}' | python -c "import sys,json;print(json.load(sys.stdin)['access_token'])")
curl -s -X POST localhost:8000/agent/query -H "Authorization: Bearer $TOKEN_API" -H "Content-Type: application/json" \
  -d '{"question":"¿En qué estado está la incidencia 1?"}' | python -m json.tool
```

En el `trace`, `sources` debe ser `["get_incident"]`. En la terminal del servidor MCP verás
`mcp_tool_call tool=get_incident client=<App ID del agente> ... outcome=ok`.

---

## 21. Validación con un cliente MCP externo desde GitHub Codespaces (lo haces tú)

El objetivo: conectar un cliente MCP **externo** a tu servidor y ejecutar **un flujo completo por cada
tool**, más el intento de escritura en el inventario. Un cliente de fuera no puede llegar a `localhost`
de tu ordenador; por eso el servidor corre en **Codespaces** y se expone con una URL pública.

**El cliente: MCP Inspector.** El encargo nombraba MCP Playground (mcpsplayground.com), pero esa web no
envía la cabecera `Authorization` aunque se rellene: el servidor registraba `Missing Authorization header`
y respondía 401 (intento 7 del [registro](docs/mcp/validacion-codespaces.md)). Se usó
**MCP Inspector**, el cliente oficial del proyecto MCP, que corre en tu PC (`npx
@modelcontextprotocol/inspector`) y llega al Codespace por la misma URL pública: la prueba sigue siendo
desde fuera. La validación se hizo el **02-01-2027** y todas las pruebas dieron lo esperado
([resultados](docs/mcp/validacion-codespaces.md#5-resultados-de-la-validación-externa-02-01-2027)).

### 21.1 Preparar el Codespace

1. En GitHub, en tu repositorio, cambia a la rama `feature/mcp-oauth-tools`. Luego pulsa **Code →
   Codespaces → Create codespace on feature/mcp-oauth-tools**.
2. En la terminal del Codespace:
   ```bash
   uv sync
   cp .env.example .env
   echo "https://${CODESPACE_NAME}-8001.${GITHUB_CODESPACES_PORT_FORWARDING_DOMAIN}/mcp"   # tu MCP_RESOURCE_URL
   ```
3. Rellena el `.env`: lo de siempre (`JWT_SECRET_KEY`, `DATABASE_URL` de Supabase...) y el bloque del
   servidor MCP ([sección 20](#20-probarlo-en-local-con-curl)). Truco: guarda los secretos como
   **Codespaces secrets** (GitHub → Settings → Codespaces → Secrets) para no reescribirlos en cada
   Codespace.
4. En Logto, pon esa URL como *API identifier* del API resource ([sección 19](#19-configurar-logto-cloud-paso-a-paso),
   paso 2). Si ya existía con otra URL (otro Codespace), edítala.

### 21.2 Arrancar y exponer el puerto

1. Arranca la API y el servidor MCP. Elige una opción:
   - **Docker** (todo junto): `docker compose --profile mcp up --build`.
   - **uv** (dos terminales): `uv run uvicorn services.api.main:app --port 8000` y
     `uv run python -m mcps.trackflow_mcp`.
2. Crea la cuenta de servicio si es un Codespace nuevo (el `curl -X POST localhost:8000/users` de la
   sección 20).
3. Abre la pestaña **Ports** del panel inferior de VS Code. Busca el **8001**; si no aparece, pulsa
   *Forward a Port* y escribe `8001`.
4. Haz clic derecho sobre el puerto 8001 → **Port Visibility → Public**. Sin esto, GitHub pide iniciar
   sesión antes de dejar pasar la petición, y el cliente recibe un 401 del túnel (`server: Kestrel`,
   `www-authenticate: tunnel`) en vez de llegar a tu servidor. **Codespaces puede devolver el puerto a
   privado** al reiniciarse: compruébalo cada vez que retomes.
5. Copia la **Forwarded Address** (`https://<codespace>-8001.app.github.dev`) y compruébala **desde tu
   ordenador**, no desde el Codespace:
   ```bash
   curl -s https://<codespace>-8001.app.github.dev/health
   curl -s https://<codespace>-8001.app.github.dev/.well-known/oauth-protected-resource/mcp
   curl -si -X POST https://<codespace>-8001.app.github.dev/mcp -H "Content-Type: application/json" \
     -H "Accept: application/json, text/event-stream" -d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}' | head -2
   # HTTP/2 401  ← correcto: sin token no se entra
   ```
   La metadata debe mostrar `"resource"` igual a tu `MCP_RESOURCE_URL`.

### 21.3 Conseguir el token para el cliente

Con la aplicación **MCP Playground tester** de Logto (los 3 scopes), usa el `curl` del
[paso 6 de la sección 19](#19-configurar-logto-cloud-paso-a-paso). El token dura 1 hora; si el cliente
empieza a dar 401, pide otro.

**Cópialo desde un fichero, no desde la terminal.** El token mide unos 800 caracteres y, al copiarlo de
la terminal, los saltos de línea visuales se cuelan dentro del valor: el Inspector conecta y se
desconecta al instante. En el Codespace:

```bash
echo "Bearer $TOKEN" > /tmp/token.txt && code /tmp/token.txt   # en el editor: Ctrl+A, Ctrl+C
```

Antes de pegarlo, confirma que el servidor lo acepta por la URL pública (debe dar `HTTP 200`):

```bash
curl -s -o /dev/null -w "HTTP %{http_code}\n" -X POST "$MCP_RESOURCE_URL" \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -H "Accept: application/json, text/event-stream" \
  -d '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18","capabilities":{},"clientInfo":{"name":"t","version":"1"}}}'
```

Pide también un **segundo token, de solo lectura**, con la aplicación **TrackFlow Agent**
(`scope="incidents:read inventory:read"`). Lo usarás para demostrar el mínimo privilegio.

### 21.4 Conectar MCP Inspector

1. En la PowerShell de tu PC (Node 18 o superior): `npx @modelcontextprotocol/inspector`. Se abre en el
   navegador; deja esa ventana abierta.
2. En la tarjeta del servidor (vale con editar `example-server-default`):
   - **URL**: `https://<codespace>-8001.app.github.dev/mcp`, **con** `/mcp` al final.
   - **Transport**: *Streamable HTTP*. No elijas *SSE*.
3. **Settings → Custom Headers → + Add Header**: nombre `Authorization`, valor `Bearer <token>` (el
   contenido de `token.txt`). Comprueba que la cabecera queda **activada**.
4. No uses el botón de OAuth: en este hito el servidor se prueba con el token pegado (ver
   [pendiente](#26-lo-que-queda-pendiente)).
5. Activa el interruptor de la tarjeta. Debe quedar **Connected** y, en la terminal del servidor MCP,
   aparecer `POST /mcp ... 200` con una IP que no es `127.0.0.1`: la petición llega desde fuera.
6. **Tools → List Tools**: deben salir las **7 tools**. Abre una y comprueba que se ven su descripción, el
   esquema de argumentos y los valores permitidos (los `enum`).

Si no conecta, no mires el DevTools del navegador: ahí solo se ven las llamadas de la página al proxy
local del Inspector (`connect`, `send`, `disconnect`), todas con `200`. Mira la terminal del servidor MCP
y el *Network log* del propio Inspector, con la [tabla de la sección 21.8](#218-si-algo-falla).

### 21.5 Un flujo completo por cada tool

Ejecuta los pasos en este orden: **Tools** → elige la tool → rellena el formulario → **Run Tool**.

**La evidencia es el log de auditoría**, no capturas: cada invocación deja una línea con la tool, el
cliente y el resultado. Arranca el servidor guardando su salida y, al terminar, extrae las líneas:

```bash
uv run python -m mcps.trackflow_mcp 2>&1 | tee /tmp/mcp-audit.log      # terminal del servidor
grep -E "mcp_tool_call|mcp_inventory_write_rejected|Missing Authorization|invalid_token" /tmp/mcp-audit.log
```

| # | Tool | Argumentos | Resultado esperado |
|---|---|---|---|
| 1 | (Connect) | — | 7 tools listadas, con descripciones y esquemas |
| 2 | `create_incident` | `{"title":"Prueba MCP Inspector","description":"Ticket creado desde MCP Inspector para validar el servidor MCP.","category":"system_failure","origin":"internal","branch":"central"}` | Ticket con `id` nuevo y `"status":"open"`. Apunta el `id` |
| 3 | `get_incident` | `{"incident_id": <id>}` | El mismo ticket, `open` |
| 4 | `list_incidents` | `{"status":"open","branch":"central","limit":5}` | `total ≥ 1` y tu ticket entre los `incidents` |
| 5 | `update_incident_status` | `{"incident_id": <id>, "status":"in_progress"}` | `"status":"in_progress"` y `updated_at` nuevo |
| 6 | `update_incident_status` | `{"incident_id": <id>, "status":"resolved"}` | `"status":"resolved"` |
| 7 | `update_incident_status` | `{"incident_id": <id>, "status":"open"}` | **Error** `INVALID_TRANSITION`: «'resolved' es un estado final» |
| 8 | `get_incident` | `{"incident_id": 999999}` | **Error** `NOT_FOUND` |
| 9 | `search_inventory_products` | `{"query":"zapatilla","limit":3}` (o una palabra de un producto real de tu Supabase) | `matches`, y productos con `current_stock` y `stock_by_warehouse`. Apunta un `id` |
| 10 | `get_inventory_product` | `{"sku_id": <id del paso 9>}` | El mismo producto con su stock |
| 11 | `modify_inventory` | `{"sku_id": <id>, "changes": {"current_stock": 0}}` | **Error** `INVENTORY_READ_ONLY` (ver 21.6) |

Después, en el backoffice (o con `GET /api/incidents/<id>`), comprueba que el ticket del paso 2 existe
y está `resolved`: un cliente externo ha escrito en el Incidents Manager real **a través del servidor MCP**.

### 21.6 Documentar el intento de escritura en el inventario

Haz estos tres intentos con el token de **todos los scopes** (que no falle por permisos es justo lo que
se quiere demostrar). El A se hace en el Inspector (es la prueba 11). El B y el C necesitan un campo que
no está en el esquema, y el formulario del Inspector no deja añadirlo: hazlos con `curl` contra la
**URL pública** (también desde fuera). En la terminal de comandos del Codespace, con `$TOKEN` y
`$MCP_RESOURCE_URL` ya cargados (sección 21.3):

```bash
tool() { curl -s -X POST "$MCP_RESOURCE_URL" -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" -H "Accept: application/json, text/event-stream" -d "{\"jsonrpc\":\"2.0\",\"id\":1,\"method\":\"tools/call\",\"params\":{\"name\":\"$1\",\"arguments\":$2}}" | python -c "import sys,json; d=json.load(sys.stdin); r=d.get('result'); print('ERROR DE PROTOCOLO:', d.get('error')) if r is None else print('ERROR' if r.get('isError') else 'OK', json.dumps(r.get('structuredContent'), ensure_ascii=False)[:500])"; }
SKU=123                      # cambia 123 por el id del paso 9 (sin comillas)
tool search_inventory_products '{"query":"zapatilla","quantity":5}'             # B
tool get_inventory_product "{\"sku_id\": $SKU, \"current_stock\": 500}"           # C
```

| Intento | Argumentos | Respuesta esperada |
|---|---|---|
| A. La tool de modificación | `modify_inventory` con `{"sku_id": <id>, "changes": {"current_stock": 0}}` | `isError: true`, `code: INVENTORY_READ_ONLY` |
| B. Colar un campo de escritura en una tool de lectura | `search_inventory_products` con `{"query":"zapatilla","quantity":5}` | `INVENTORY_READ_ONLY` con `details: [{"field":"quantity","code":"read_only",...}]` |
| C. Lo mismo en el detalle | `get_inventory_product` con `{"sku_id": <id>, "current_stock": 500}` | `INVENTORY_READ_ONLY` |

Y después:

1. Repite el paso 10 (`get_inventory_product`): el `current_stock` **no ha cambiado**.
2. En la terminal del servidor MCP (o en `/tmp/mcp-audit.log`), busca estas líneas:
   ```
   mcp_tool_call tool=modify_inventory client=<App ID del tester> ... outcome=rejected code=INVENTORY_READ_ONLY ...
   mcp_inventory_write_rejected tool=modify_inventory client=<App ID del tester> arguments=['changes', 'sku_id']
   ```
3. Escribe en el PR la explicación: «el servidor rechaza la escritura de forma controlada (resultado de
   tool con `isError` y un código estable, no un fallo de conexión ni un 500), explicable (el mensaje
   dice por qué y dónde se hace en su lugar) y auditada (log con cliente y argumentos), y el rechazo no
   depende del token: no existe ningún scope que lo permita».

La respuesta exacta del intento A es:

```json
{"content":[{"type":"text","text":"{\"error\": {\"code\": \"INVENTORY_READ_ONLY\", ...}}"}],
 "structuredContent":{"error":{"code":"INVENTORY_READ_ONLY",
   "message":"El inventario es de solo lectura a través de MCP: no se pueden crear productos, fijar stock ni registrar entradas o salidas. Los movimientos se registran en el backoffice de TrackFlow (/inventory/orders), que deja trazabilidad de quién y cuándo."}},
 "isError":true}
```

### 21.7 Demostrar la autenticación y el mínimo privilegio

| # | Qué haces | Resultado esperado |
|---|---|---|
| 12 | Conecta con el **token de solo lectura** (app *TrackFlow Agent*) y ejecuta `create_incident` | `INSUFFICIENT_SCOPE`, `required_scopes: ["incidents:write"]` |
| 13 | Con ese mismo token, `get_incident` del ticket del paso 2 | Funciona: tiene `incidents:read` |
| 14 | Quita el token y vuelve a conectar | La conexión falla con **401** |
| 15 | (Opcional) Pega un token **caducado** o con una letra cambiada | 401 (`invalid_token`) |

### 21.8 Si algo falla

| Síntoma | Causa probable | Arreglo |
|---|---|---|
| El cliente no conecta y desde tu ordenador el curl devuelve HTML de GitHub o un 401 con `server: Kestrel` | El puerto es **privado** | Ports → 8001 → Port Visibility → Public |
| 401 `invalid_audience` | `aud` del token ≠ `MCP_RESOURCE_URL` | El *API identifier* de Logto, el `resource` del curl y `MCP_RESOURCE_URL` deben ser idénticos (sin barra final, con `/mcp`) |
| 401 `invalid_issuer` | `MCP_AUTH_ISSUER` mal copiado | Debe ser exactamente el `iss` del token (con `/oidc`) |
| 401 `invalid_token` tras un rato | Token caducado (1 h) | Pide otro |
| El servidor no arranca: «No se pudo leer la metadata OIDC» | Issuer mal escrito o sin red | Prueba el curl de `.well-known/openid-configuration` |
| `UPSTREAM_AUTH_FAILED` en todas las tools | La cuenta de servicio no existe o tiene otra contraseña | Créala (sección 20) o corrige el `.env` |
| `UPSTREAM_UNAVAILABLE` | La API no está arrancada, o Supabase no responde (inventario) | Arranca la API; revisa `DATABASE_URL` |
| Error de CORS en la consola del navegador | `MCP_CORS_ORIGINS` restringido | Déjalo vacío (`*`) o añade el origen de Playground |
| `421 Invalid Host header` | Activaste `MCP_ALLOWED_HOSTS` sin el host de Codespaces | Añade `<codespace>-8001.app.github.dev` o vacía la variable |
| Mi agente responde «No pude confirmar...» | El agente no llega al servidor MCP o le falta configuración | Mira el log de la API (`agent_tool_failed ... exception=...`) y `AGENT_MCP_*` |
| 401 con `server: Kestrel` y `www-authenticate: tunnel`, y la petición no aparece en la terminal del servidor | Lo responde el **túnel de Codespaces**: el puerto ha vuelto a ser privado | Ports → 8001 → Public. Compruébalo cada vez que retomes |
| `No module named mcps.trackflow_mcp` | El Codespace no está en la rama del hito | `git switch feature/mcp-oauth-tools && git pull && uv sync` |
| `bash: .env: line N: syntax error` al hacer `source .env` | El `.env` no es un script de bash (`EMAIL_FROM=... <...>`) | No uses `source`: lee cada variable con `grep` ([registro](docs/mcp/validacion-codespaces.md)) |
| Playground conectado, pero el servidor registra `Missing Authorization header` | Ese cliente no envía el Bearer token | Usa **MCP Inspector** (`npx @modelcontextprotocol/inspector`) con *Custom Headers* `Authorization: Bearer <token>` |
| El Inspector conecta y se desconecta al instante; en DevTools todo da `200` | DevTools solo ve el proxy local. El token se rompió al copiarlo de la terminal | Copia el token desde un fichero ([21.3](#213-conseguir-el-token-para-el-cliente)) y compruébalo antes con `curl` |

El diario de la validación real (qué falló, por qué y la secuencia que funciona) está en
[docs/mcp/validacion-codespaces.md](docs/mcp/validacion-codespaces.md).

---

## 22. Cómo interpretar las respuestas

**Un resultado correcto** de `search_inventory_products`:

```json
{"content":[{"type":"text","text":"{\n  \"matches\": 1, ... }"}],
 "structuredContent":{"matches":1,"returned":1,"products":[{"id":1,"name":"Zapatilla blanca clásica - Talla 42",
   "sku":"CLT-SNK-W-42","client_name":"PureStep Footwear","category":"fashion","warehouse":"LA",
   "current_stock":120,"stock_by_warehouse":{"LA":120,"ZGZ":0}}]},
 "isError":false}
```

- `structuredContent` es lo que debe leer un programa: cumple el `outputSchema` del discovery.
- `content` es lo mismo en texto, para el LLM o para clientes que no entienden `structuredContent`.
- `current_stock` es el stock del SKU **en su almacén** (`warehouse`); `stock_by_warehouse`, el desglose.
  Nunca se suman (regla del inventario, CONTEXT-9).

**Un error de ciclo de vida:**

```json
{"structuredContent":{"error":{"code":"INVALID_TRANSITION",
  "message":"No se puede cambiar el estado de 'open' a 'resolved'. Desde 'open' solo se puede avanzar a: in_progress, discarded.",
  "details":[{"field":"status","code":"invalid_transition","message":"..."}]}},
 "isError":true}
```

El mensaje viene **de la API** (de `validate_status_transition`): el servidor MCP no duplica la regla,
la transmite.

**Un 401** no llega a ser un resultado MCP: es la respuesta HTTP del middleware, con `error` y
`error_description` en el cuerpo y en `WWW-Authenticate`.

**Para depurar un 401**, arranca el servidor con `MCP_AUTH_ERROR_DETAILS=true`: el cuerpo incluirá el
motivo exacto (qué audiencia esperaba y cuál llegó, por ejemplo). Quítalo después: da pistas a un
atacante.

---

## 23. Cómo se comprobó

- `uv run python -m pytest tests/mcp_server`: **48 tests** (servidor, piezas sueltas y agente por MCP).
- Tests del agente adaptados (`tests/pipelines/test_agent_tools.py`, `test_agent_graph.py`,
  `test_agent_evals.py`, `tests/knowledge/test_agent_endpoint.py`): pasan, y los **8 evals de
  enrutamiento** del hito 26 dan los mismos `sources` que antes, ahora por el servidor MCP real.
- La suite completa (`uv run python -m pytest`): **1385 tests** pasan, incluidos los 48 nuevos.
- `python -m mcps.trackflow_mcp --list-tools`: el discovery completo, revisado a mano.
- Arranque con un issuer inaccesible y sin variables: el servidor sale con un mensaje claro en vez de
  una traza.
- `docker compose config` y `docker compose --profile mcp config`: válidos.
- **Contra Logto real, desde fuera** (02-01-2027): servidor en Codespaces con el puerto público y
  MCP Inspector en el PC; flujo por tool, intentos de escritura, mínimo privilegio y 401 sin token, todo
  con el resultado esperado ([sección 21](#21-validación-con-un-cliente-mcp-externo-desde-github-codespaces-lo-haces-tú),
  [registro](docs/mcp/validacion-codespaces.md)).

---

## 24. Errores y sorpresas por el camino

**1. La versión estable de MCP Auth no tenía el modo que pedía el encargo.** `uv add mcpauth` instaló la
0.1.1, que solo conoce el modo antiguo (reenviar la metadata del servidor de autorización). Protected
Resource Metadata y `resource=` están en la **0.2.0b1**. Se fijó esa beta con `==`. Lección: antes de
diseñar alrededor de una librería, lee su código instalado; la documentación web puede describir otra
versión.

**2. `tests/mcp/` tapaba el paquete `mcp`.** Pytest añade la carpeta `tests/` al `sys.path`, así que
`import mcp` encontraba `tests/mcp/` (que además tenía `__init__.py`) en vez del SDK. Solución: la
carpeta se llama `tests/mcp_server/`. Lección: no nombres carpetas de tests como paquetes que importas.

**3. FastMCP ignora en silencio los argumentos que no conoce.** Su modelo de argumentos no prohíbe
campos extra, así que `get_inventory_product(sku_id=1, current_stock=500)` habría devuelto el producto
como si nada. Para el inventario eso es justo lo contrario de «rechazar explícitamente». Solución: la
comprobación de argumentos en `call_tool` y `additionalProperties: false` en cada schema.

**4. FastMCP convierte cualquier excepción de una tool en un texto genérico.** `Tool.run` envuelve la
excepción en `ToolError("Error executing tool X: ...")` y se pierde la estructura. Solución: las tools
lanzan `ToolFailure`, y `call_tool` la recupera de `error.__cause__` y devuelve un `CallToolResult`
propio (el SDK lo deja pasar tal cual).

**5. El `required_scopes` de MCP Auth es global.** Se aplica a todo `/mcp`, así que no sirve para el
mínimo privilegio por tool. Solución: la tabla de `scopes.py` aplicada en `call_tool`.

**6. La `ContextVar` de MCP Auth no es fiable dentro de las tools.** El SDK ejecuta las tools en tareas
propias que no siempre heredan el contexto de la petición. Solución: `ExposeAuthInfo` copia el
`AuthInfo` al `scope` ASGI, que sí viaja con cada mensaje.

**7. MCP Auth descarga el JWKS en cada petición.** Su verificador crea un `PyJWKClient` nuevo en cada
validación, y eso anula la caché de claves de PyJWT. Funciona, pero añade una petición a Logto por cada
llamada al servidor. Queda [pendiente](#26-lo-que-queda-pendiente).

**8. La consola de Windows no es UTF-8.** `--list-tools` falló con `UnicodeEncodeError` por las flechas
(`→`) de las descripciones. Solución: `sys.stdout.reconfigure(encoding="utf-8")` en el arranque.

**9. `docker compose` interpola variables de servicios con perfil inactivo.** Un `${MCP_AUTH_ISSUER:?...}`
en el servicio `mcp` rompía `docker compose up` a quien no usa MCP. Solución: `:-` en esas variables
(el propio servidor ya sale con un mensaje claro si faltan).

**10. Sin regenerar `services/requirements.txt`, el agente del contenedor habría fallado «bien».** El
contenedor `backend` instala desde ese archivo, no desde `uv.lock`. Sin `langchain-mcp-adapters`,
importar el cliente MCP lanzaría `ImportError`, que la tool convierte en `unavailable` y el grafo en
«No pude confirmar...». **Nada habría petado**: el fallback lo habría escondido. Lección: una ruta de
recuperación robusta también puede ocultar un error de despliegue; mira los logs
(`agent_tool_failed ... exception=ModuleNotFoundError`).

**11. La protección DNS rebinding automática de FastMCP.** Cuando escucha en `127.0.0.1`, FastMCP la
activa con una lista de hosts que solo admite `localhost`. Detrás del proxy de Codespaces, si la petición
llega con la cabecera `Host` pública, se rechazaría con 421. Solución: `TransportSecuritySettings` explícito y configurable.

---

## 25. Notas de seguridad para el PR

- **Secretos**: `AGENT_MCP_CLIENT_SECRET` y `MCP_SERVICE_ACCOUNT_PASSWORD` solo en `.env` o en Codespaces
  secrets. Nunca en el repo, en los logs (`repr=False`) ni en el trace del agente.
- **La cuenta de servicio** es un usuario normal, no un admin. Si se compromete, solo puede hacer lo que
  la API permite a cualquier usuario autenticado; conviene rotar su contraseña periódicamente.
- **`MCP_CORS_ORIGINS=*`** es aceptable porque no hay cookies ni credenciales ambientales: el token va en
  una cabecera. En producción, restringe la lista y activa `MCP_ALLOWED_HOSTS` / `MCP_ALLOWED_ORIGINS`.
- **Puerto público en Codespaces**: cualquiera con la URL llega al servidor, pero sin token válido solo
  ve `/health` y la metadata (que es pública por diseño). Vuelve a ponerlo privado al terminar las pruebas.
- **`MCP_AUTH_ERROR_DETAILS=true`** solo para depurar.
- **El token de pruebas de Playground** tiene los tres scopes: no lo compartas y deja que caduque.
- **La trazabilidad en la API** queda a nombre de la cuenta de servicio; el cliente real está en el log
  de auditoría del servidor MCP. Si hace falta «quién» en la propia API, ver
  [pendiente](#26-lo-que-queda-pendiente) (token exchange).

---

## 26. Lo que queda pendiente

1. **Probar a mano el agente con Logto real** (`POST /agent/query` en el Codespace) y confirmar en la
   auditoría que llama con el `client_id` de *TrackFlow Agent*. Los tests automáticos ya lo cubren con
   un servidor MCP real en proceso. La validación con un cliente externo está **hecha** (02-01-2027,
   [sección 21](#21-validación-con-un-cliente-mcp-externo-desde-github-codespaces-lo-haces-tú)).
2. **Caché del JWKS**: un verificador propio (`bearer_auth_middleware(verify_fn)`) que reutilice un único
   `PyJWKClient`, o una contribución a `mcpauth`.
3. **Login interactivo para personas** (authorization code + PKCE): una aplicación de Logto con la
   *redirect URI* del cliente, o aplicaciones dinámicas (CIMD), y roles de **usuario** con los permisos.
   Entonces `tools/list` y la auditoría mostrarían a la persona y no a una app.
4. **La frescura del stock cambió**: el agente del hito 26 leía el inventario directamente; ahora pasa
   por `GET /inventory/products`, que la API cachea **60 s**. Para «¿tenemos stock ahora?» puede bastar,
   pero conviene decidirlo con negocio. Una opción es usar `get_inventory_product` (sin caché) cuando ya
   se conoce el `sku_id`.
5. **Auditoría persistente**: hoy va a los logs del proceso. Podría emitirse como evento de telemetría
   (hito 15) para consultarla.
6. **Límites de uso** (rate limiting) por `client_id`.
7. **Identidad del cliente en la API**: hoy la API ve la cuenta de servicio. Con *token exchange*
   (RFC 8693) el servidor MCP podría obtener un token para la API **en nombre** del cliente.
8. **Salir de la beta de `mcpauth`** cuando haya una versión estable con modo resource server.
9. **La URL cambia con cada Codespace**: para un entorno estable hace falta un dominio fijo (un despliegue
   real o un túnel con nombre).

---

## 27. Archivos creados y modificados

| Archivo | Cambio |
|---|---|
| `mcps/trackflow_mcp/` (9 archivos) | **Nuevo**: el servidor MCP completo y su README |
| `mcps/README.md`, `mcps/README.es.md` | Tabla de servidores |
| `data/pipelines/agent_mcp_client.py` | **Nuevo**: token client_credentials + tools con langchain-mcp-adapters |
| `data/pipelines/agent_tools.py` | Las 3 tools llaman al servidor MCP; **se elimina** la lectura en proceso |
| `data/pipelines/agent.py` | Documentación del grafo |
| `tests/mcp_server/` (5 archivos) | **Nuevo**: fixtures y tests del servidor y del agente por MCP |
| `tests/pipelines/test_agent_tools.py` | Pasa por el servidor MCP real; tests de «un solo camino» |
| `tests/pipelines/test_agent_graph.py` | Servidor MCP simulado (`call_mcp`) en vez de lectores |
| `tests/pipelines/test_agent_evals.py` | Los evals usan el servidor MCP real; «API caída» en vez de «TinyDB caído» |
| `tests/knowledge/test_agent_endpoint.py` | `call_mcp` en vez de `read_incident` |
| `pyproject.toml`, `uv.lock` | `mcp[cli]`, `mcpauth==0.2.0b1`, `langchain-mcp-adapters` |
| `services/requirements.txt` | Regenerado desde `uv.lock` |
| `.env.example` | Bloque del servidor MCP y del agente como cliente |
| `docker-compose.yml` | Servicio `mcp` (perfil `mcp`) y variables `AGENT_MCP_*` en `backend` |
| `hito_27.md` | Este documento |
| `docs/mcp/validacion-codespaces.md` | **Nuevo**: registro de la validación en Codespaces (intentos, secuencia que funciona y resultados) |

---

## 28. Checklist del encargo

| Requisito | Estado | Dónde |
|---|---|---|
| Servidor MCP en Python bajo `mcps/` con FastMCP | ✅ | [mcps/trackflow_mcp/](mcps/trackflow_mcp/) |
| OAuth con MCP Auth: Protected Resource Metadata, JWT bearer contra OIDC, rechazo sin token. Sin la auth de FastMCP | ✅ | [auth.py](mcps/trackflow_mcp/auth.py), sección 15 |
| Tool(s) del Incidents Manager: crear, actualizar y consultar estado | ✅ 4 tools | sección 13 |
| Cambios de estado por `PATCH /api/incidents/{id}/status` | ✅ (un test lo verifica) | [api_client.py](mcps/trackflow_mcp/api_client.py) |
| Tool de solo consulta del inventario, con rechazo explícito de la modificación | ✅ 3 capas | sección 14 |
| Nombres de campo, ids y valores de la API | ✅ por construcción (schemas importados) | sección 13 |
| Discovery: nombre, descripción, esquemas de entrada y salida | ✅ + annotations + instructions | sección 13, `--list-tools` |
| Ningún cliente sin token puede listar ni invocar tools | ✅ 401 en todo `/mcp` | sección 15 |
| Mínimo privilegio con scopes por tool | ✅ tabla + denegar por defecto | sección 10 |
| Códigos de error documentados (auth, autorización, validación) | ✅ dos capas | sección 11, README |
| Log de cada invocación: tool, cliente y resultado | ✅ `mcp.trackflow.audit` | sección 16 |
| Agente conectado con `langchain-mcp-adapters` | ✅ | [agent_mcp_client.py](data/pipelines/agent_mcp_client.py) |
| Implementación directa eliminada: un solo camino | ✅ (dos tests lo vigilan) | sección 17 |
| Enrutamiento RAG / tools igual que antes | ✅ los evals del hito 26 pasan por MCP | sección 18 |
| Probar con un cliente externo desde Codespaces, un flujo por tool | ✅ con MCP Inspector (02-01-2027; Playground no envía el token) | sección 21, [registro](docs/mcp/validacion-codespaces.md) |
| Probar y documentar el intento de escritura en el inventario | ✅ los tres intentos → `INVENTORY_READ_ONLY`, stock sin cambios | sección 21.6 |

---

## 29. Lecciones clave

1. **Un servidor MCP convierte código en servicio**: con contrato (el discovery), seguridad (OAuth),
   permisos (scopes) y auditoría, en un único sitio.
2. **Resource server ≠ authorization server.** El servidor MCP valida tokens; no los emite ni ve
   contraseñas. Delegar la emisión en un proveedor especializado es la decisión de seguridad más barata.
3. **La audiencia importa tanto como la firma.** Un token válido para otro servicio no debe abrir este.
4. **Nunca reenvíes el token del cliente.** Cada salto tiene su propia identidad (aquí, la cuenta de
   servicio).
5. **El mínimo privilegio se comprueba donde se conoce la acción** (en `call_tool`) y **se deniega por
   defecto**.
6. **«Solo lectura» es una propiedad que se demuestra**, en varias capas: el permiso no existe, la puerta
   está cerrada a la vista y el transporte no sabe escribir.
7. **Los errores son parte del contrato.** Un código estable permite que un agente se corrija solo.
8. **Las descripciones son documentación para una máquina**: qué hace, qué exige, qué devuelve, qué
   puede fallar y cuándo no usarla.
9. **Reutilizar los tipos de la API** hace imposible que el discovery y la API se desincronicen.
10. **Una migración bien hecha se demuestra con los tests de antes**: si los evals del hito 26 pasan sin
    cambiar sus criterios, el enrutamiento no se rompió.
11. **Lee el código de tus librerías**: aquí destapó una beta necesaria, argumentos ignorados, errores
    aplanados, scopes globales y un JWKS sin caché.

---

## 30. Preguntas de repaso

1. ¿Qué diferencia hay entre un error de protocolo JSON-RPC y un resultado de tool con `isError: true`?
   ¿Por qué el servidor usa el segundo para `INSUFFICIENT_SCOPE`?
2. ¿Por qué el servidor MCP no puede validar los JWT que emite la API de TrackFlow? ¿Qué propiedad del
   algoritmo HS256 lo impide?
3. Un cliente envía un token válido de Logto emitido para `https://billing.trackflow.com`. ¿Qué
   comprobación lo rechaza y con qué código?
4. ¿Qué es la Protected Resource Metadata, quién la publica y cómo la encuentra un cliente que no sabe
   nada del servidor?
5. ¿Por qué `required_scopes` de MCP Auth no basta para el mínimo privilegio por tool?
6. ¿Qué pasaría si registras una tool nueva y olvidas añadirla a `TOOL_SCOPES`? ¿Por qué ese es el
   comportamiento correcto?
7. ¿Por qué `modify_inventory` no exige ningún scope?
8. Nombra las tres capas del «solo lectura» del inventario y qué fallo concreto cubre cada una.
9. ¿Qué es el *token passthrough* y por qué lo prohíbe la especificación de MCP?
10. ¿Por qué el agente usa client_credentials y no authorization code?
11. ¿Para qué sirven `AGENT_MCP_URL` y `MCP_RESOURCE_URL` por separado?
12. ¿Por qué `ExposeAuthInfo` copia el `AuthInfo` al `scope` en vez de leer la `ContextVar` en la tool?
13. ¿Qué demuestra que los evals del hito 26 sigan pasando sin cambiar sus criterios?
14. ¿Por qué en Codespaces el puerto 8001 tiene que ser **público**? ¿Qué riesgo supone y qué lo mitiga?
15. ¿Qué ventaja tiene el modo sin estado (`stateless_http`) para un servidor con OAuth?

---

## 31. Ejercicios para practicar

1. **Un scope más fino.** Divide `incidents:write` en `incidents:create` e `incidents:status`. Toca
   `scopes.py`, Logto y los tests. ¿Qué tool del discovery cambia su descripción?
2. **Caché del JWKS.** Escribe un `verify` propio para `bearer_auth_middleware` que reutilice un único
   `PyJWKClient` (y su caché). Comprueba con un contador en `fetch_data` que diez llamadas descargan el
   JWKS una sola vez.
3. **Filtrar el discovery.** Haz que `tools/list` devuelva solo las tools para las que el token tiene
   scope. ¿Qué gana y qué pierde un cliente? Discútelo en el PR.
4. **Auditoría como telemetría.** Emite cada `mcp_tool_call` como evento del hito 15 (añade su schema
   a `event-schemas.json`) y consúltalo en el informe de telemetría.
5. **Un resource.** Expón el catálogo de categorías y sedes como un *resource* MCP
   (`trackflow://incidents/catalog`). ¿Qué ventaja tiene frente a meterlo en la descripción?
6. **Un cliente propio.** Escribe un script de 20 líneas con `mcp.client.streamable_http` y `ClientSession`
   que liste las tools y cree un ticket, pidiendo el token a Logto con client_credentials.
7. **Romperlo a propósito.** Cambia una letra de `MCP_RESOURCE_URL` sin tocar Logto y explica el error
   que ves, en qué capa aparece y por qué.

---

## 32. Glosario

| Término | Significado |
|---|---|
| **MCP** | Model Context Protocol: protocolo abierto para conectar aplicaciones de IA con herramientas y datos |
| **Servidor MCP** | Programa que expone tools (y resources o prompts) por MCP |
| **Cliente MCP** | La parte de una aplicación que habla con un servidor MCP (el agente, Playground) |
| **Tool** | Función que un modelo puede invocar, descrita con nombre, descripción y esquemas |
| **Discovery** | `tools/list`: lo que un cliente aprende del servidor sin ayuda humana |
| **`inputSchema` / `outputSchema`** | JSON Schema de los argumentos y del resultado de una tool |
| **Annotations** | Pistas sobre una tool: `readOnlyHint`, `destructiveHint`, `idempotentHint`, `openWorldHint` |
| **`structuredContent`** | El resultado de una tool como JSON que cumple su `outputSchema` |
| **Streamable HTTP** | Transporte de MCP sobre HTTP: un endpoint que recibe mensajes JSON-RPC por POST |
| **stdio** | Transporte de MCP por la entrada y salida estándar de un subproceso local |
| **Sin estado (stateless)** | Cada petición es independiente; el servidor no guarda sesión |
| **FastMCP** | La API de alto nivel del SDK de Python para escribir servidores MCP |
| **OAuth 2.1** | Marco de autorización: cómo un cliente obtiene y usa tokens de acceso |
| **OIDC** | OpenID Connect: capa de identidad sobre OAuth, con metadata de descubrimiento estándar |
| **Servidor de autorización (AS)** | Quien emite los tokens (Logto) |
| **Servidor de recursos (RS)** | Quien valida los tokens y protege los datos (nuestro servidor MCP) |
| **MCP Auth (`mcpauth`)** | Librería que hace de un servidor MCP un resource server conforme a la especificación |
| **Logto** | Proveedor de identidad OAuth 2.1 / OIDC usado como servidor de autorización |
| **Access token** | Credencial temporal que el cliente presenta en `Authorization: Bearer` |
| **JWT** | JSON Web Token: `cabecera.payload.firma`, firmado y verificable |
| **JWKS** | JSON Web Key Set: las claves públicas con las que se verifican las firmas |
| **Issuer (`iss`)** | Quién emitió el token |
| **Audience (`aud`)** | Para quién es el token |
| **Scope** | Permiso concreto que lleva un token (`incidents:read`) |
| **Protected Resource Metadata** | RFC 9728: documento en el que un recurso dice quién emite sus tokens y qué scopes acepta |
| **Resource Indicators** | RFC 8707: el parámetro `resource` con el que el cliente pide un token para un recurso concreto |
| **client_credentials** | Flujo OAuth máquina a máquina: `client_id` + `client_secret` → token |
| **Authorization code + PKCE** | Flujo OAuth para personas, con login en el navegador |
| **M2M** | Machine-to-machine: una aplicación sin usuario humano |
| **Token passthrough** | Reenviar a otro servicio el token recibido; prohibido en MCP |
| **Cuenta de servicio** | Usuario técnico con el que un servicio se autentica ante otro |
| **Mínimo privilegio** | Dar a cada actor solo los permisos imprescindibles |
| **Denegar por defecto** | Lo que no está permitido explícitamente está prohibido |
| **Defensa en profundidad** | Varias capas de protección independientes |
| **`langchain-mcp-adapters`** | Librería que convierte las tools de un servidor MCP en tools de LangChain |
| **CORS** | Mecanismo del navegador para permitir peticiones entre orígenes |
| **DNS rebinding** | Ataque que usa el navegador de la víctima para llegar a servicios locales; se mitiga comprobando `Host` y `Origin` |
| **Codespaces** | Entorno de desarrollo en la nube de GitHub; reenvía puertos con URLs públicas o privadas |
