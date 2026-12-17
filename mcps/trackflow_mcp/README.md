# `trackflow_mcp`: servidor MCP del Incidents Manager y del inventario

Servidor **MCP** (Model Context Protocol) que expone dos sistemas internos de TrackFlow a cualquier cliente MCP autorizado:

- **Incidents Manager**: consultar, crear y cambiar el estado de tickets.
- **Inventario**: **solo consulta**. Cualquier intento de modificarlo se rechaza explícitamente.

| | |
|---|---|
| Transporte | Streamable HTTP, sin estado (`stateless_http`), respuestas JSON |
| Endpoint | `POST <MCP_RESOURCE_URL>` (normalmente `.../mcp`) |
| Autorización | OAuth 2.1 con **MCP Auth** (`mcpauth`) en modo *resource server*. Los tokens (JWT) los emite **Logto** |
| Metadata del recurso | `GET /.well-known/oauth-protected-resource/mcp` (RFC 9728, pública) |
| Salud | `GET /health` (pública) |
| Datos | La API de TrackFlow por HTTP, con una cuenta de servicio. No toca TinyDB ni Supabase |

La teoría, las decisiones de diseño y la guía paso a paso (Logto, Codespaces y MCP Playground) están en [hito_27.md](../../hito_27.md).

## Arrancar

```bash
cp .env.example .env                              # rellena el bloque "Servidor MCP de TrackFlow"
uv run python -m mcps.trackflow_mcp --list-tools  # discovery completo en JSON (no arranca ni pide token)
uv run python -m mcps.trackflow_mcp               # escucha en MCP_HOST:MCP_PORT (127.0.0.1:8001)
# o con Docker:  docker compose --profile mcp up --build
```

Variables: `MCP_AUTH_ISSUER`, `MCP_RESOURCE_URL`, `MCP_SERVICE_ACCOUNT_EMAIL` y `MCP_SERVICE_ACCOUNT_PASSWORD` son obligatorias (ver [.env.example](../../.env.example)).

## Scopes

| Scope | Permite |
|---|---|
| `incidents:read` | `get_incident`, `list_incidents` |
| `incidents:write` | `create_incident`, `update_incident_status` |
| `inventory:read` | `get_inventory_product`, `search_inventory_products` |

**No existe `inventory:write`.** Para listar tools basta con un token válido; para invocar cada una, su scope. La tabla vive en [scopes.py](scopes.py) y deniega por defecto: una tool sin scope declarado no se puede invocar.

## Tools

| Tool | Scope | Qué hace | Annotations |
|---|---|---|---|
| `get_incident(incident_id)` | `incidents:read` | Un ticket con su estado actual (`IncidentRead`) | read-only, idempotente |
| `list_incidents(status?, origin?, branch?, category?, limit=20)` | `incidents:read` | Total, reparto por estado y las `limit` más recientes | read-only, idempotente |
| `create_incident(title, description, category, origin, branch)` | `incidents:write` | Crea un ticket (nace `open`) | escritura, no idempotente |
| `update_incident_status(incident_id, status)` | `incidents:write` | Cambia el estado por el ciclo de vida (`PATCH /api/incidents/{id}/status`) | escritura, **destructiva** (los estados finales no se deshacen) |
| `get_inventory_product(sku_id)` | `inventory:read` | Un SKU con `current_stock` y `stock_by_warehouse` | read-only, idempotente |
| `search_inventory_products(query, warehouse?, category?, limit=10)` | `inventory:read` | Productos cuyo nombre o SKU contiene todas las palabras | read-only, idempotente |
| `modify_inventory(...)` | — | **Siempre** responde `INVENTORY_READ_ONLY`. Existe para que el rechazo sea explícito y descubrible | read-only |

Ciclo de vida de `status`: `open → in_progress | discarded`, `in_progress → resolved | discarded`. `resolved` y `discarded` son finales.

Los valores de dominio (`branch`, `category`, `origin`, `status`, `warehouse`) y los schemas de salida se importan de los schemas públicos de la API ([incident_models.py](../../services/api/incident_models.py), [schemas.py](../../services/schemas.py)), así que coinciden con ella por construcción. Todo `inputSchema` declara `additionalProperties: false`: un argumento no declarado se rechaza, no se ignora.

## Errores

**Capa HTTP** (MCP Auth, antes de llegar a MCP). Siempre `401` con `WWW-Authenticate: Bearer error="...", resource_metadata="<url de la metadata>"`:

| `error` | Cuándo |
|---|---|
| `missing_auth_header` | Sin cabecera `Authorization` |
| `invalid_auth_header_format` / `missing_bearer_token` | Cabecera mal formada |
| `invalid_token` / `token_verification_failed` | Firma no válida, token caducado o un JWT corrupto |
| `invalid_issuer` | El token no lo emitió el Logto configurado |
| `invalid_audience` | El token es para otro recurso (`aud` ≠ `MCP_RESOURCE_URL`) |

**Capa de tool** (el token es válido). Resultado con `isError: true`; el texto y `structuredContent` llevan `{"error": {"code", "message", "details"?, "required_scopes"?}}`:

| `code` | Cuándo | Qué hacer |
|---|---|---|
| `INSUFFICIENT_SCOPE` | Al token le falta el scope de la tool (`required_scopes`) | Pedir un token con ese scope |
| `VALIDATION_ERROR` | Tipo o valor no válido, o argumento no declarado (`details[].field/code`) | Corregir la llamada |
| `INVALID_TRANSITION` | Cambio de estado fuera del ciclo de vida | Usar un estado permitido (el mensaje los dice) |
| `NOT_FOUND` | El ticket o el SKU no existe | — |
| `INVENTORY_READ_ONLY` | Cualquier intento de modificar el inventario | No hay alternativa por MCP: usar el backoffice |
| `UNKNOWN_TOOL` | La tool no existe | `tools/list` |
| `UPSTREAM_UNAVAILABLE` | La API de TrackFlow no respondió o devolvió un 5xx | Reintentar más tarde |
| `UPSTREAM_AUTH_FAILED` | La cuenta de servicio no puede iniciar sesión en la API | Revisar la configuración del servidor |
| `INTERNAL_ERROR` | Fallo inesperado (el detalle solo va al log) | Reportarlo |

## Auditoría

Cada `tools/call` deja una línea en el logger `mcp.trackflow.audit`, vaya bien o mal:

```
mcp_tool_call tool=create_incident client=<client_id de Logto> subject=<sub> scopes=incidents:write outcome=ok code=- duration_ms=41.2
mcp_tool_call tool=modify_inventory client=... outcome=rejected code=INVENTORY_READ_ONLY duration_ms=0.4
mcp_inventory_write_rejected tool=modify_inventory client=... arguments=['changes', 'sku_id']
```

`outcome` puede ser `ok`, `rejected` (scope, solo lectura o tool desconocida) o `error`. Nunca se registran los valores de los argumentos ni el token.

## Tests

```bash
uv run python -m pytest tests/mcp_server -v
```

Los tests levantan el servidor real en un puerto (uvicorn), con la API de TrackFlow detrás. Logto se sustituye por una clave RSA del propio test.
