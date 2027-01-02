# Validación del servidor MCP desde Codespaces: registro y guía para retomarla

Diario de la validación del hito 27 con Logto real, GitHub Codespaces y un cliente MCP externo.
Sirve para **retomarla sin depender de ninguna conversación**: qué está hecho, qué falló y por qué,
y la secuencia de comandos que funciona. La teoría está en [hito_27.md](../../hito_27.md) (secciones 19-21).

> No pongas aquí secretos: ni App secrets, ni contraseñas, ni tokens. Las URLs y el issuer no son
> secretos, pero se dejan como `<...>` para que el documento valga para cualquier Codespace.

---

## 1. Estado (02-01-2027): validación externa completada

| Pieza | Estado |
|---|---|
| Logto: API resource (identifier = URL del Codespace), 3 permisos, roles M2M y apps *TrackFlow Agent* y *MCP Playground tester* | ✅ Hecho |
| `.env` local reorganizado con la estructura de `.env.example`, sin perder valores | ✅ Hecho |
| `.env` comprobado contra Logto: el agente recibe solo `incidents:read inventory:read` | ✅ Hecho |
| Codespace en la rama `feature/mcp-oauth-tools` con `uv sync` | ✅ Hecho |
| API (8000) y servidor MCP (8001) arrancados en el Codespace | ✅ Funcionan |
| Cuenta de servicio creada; login `200` | ✅ Hecho |
| `curl` con token por la URL pública: 7 tools, `list_incidents` OK, auditoría `mcp_tool_call ... outcome=ok` | ✅ Hecho |
| `curl` sin token → 401 | ✅ Hecho (31-12) |
| **Pruebas internas completas en el Codespace (`localhost:8001`)**: flujo de tickets, `INVALID_TRANSITION`, `NOT_FOUND`, inventario, 3 intentos de escritura → `INVENTORY_READ_ONLY`, token del agente → `INSUFFICIENT_SCOPE`, auditoría | ✅ Hecho (31-12) |
| El agente de la API usa el MCP con Logto real (`/agent/query`) | ⏳ Pendiente de probar a mano (los tests automáticos del agente ya pasan por el servidor MCP) |
| Cliente externo conectado por la URL pública | ✅ **MCP Inspector 2.13.0** desde el PC (02-01-2027). mcpsplayground.com descartado: no envía el Bearer token (intento 7) |
| Flujo por tool, intentos de escritura, mínimo privilegio y 401 sin token | ✅ Hecho (02-01-2027): todas las pruebas dan lo esperado ([sección 5](#5-resultados-de-la-validación-externa-02-01-2027)) |

**Siguiente paso:** probar el agente con `/agent/query` y Logto real, y abrir el PR. La evidencia de la
validación son las líneas de auditoría del servidor (sección 5), no capturas.

---

## 2. Registro de intentos

| # | Síntoma | Causa | Solución |
|---|---|---|---|
| 1 | El agente tenía permiso de escritura | En `AGENT_MCP_CLIENT_ID/SECRET` estaba la app *MCP Playground tester* | Poner los de **TrackFlow Agent**. Solo el agente va en el `.env`; el tester solo sirve para pedir tokens a mano |
| 2 | `grep: El término "grep" no se reconoce` | Comando de Linux pegado en PowerShell del PC | Casi todo va en la terminal del **Codespace** (`@usuario ➜ ... $`). En el PC (`PS C:\...>`) solo el `curl.exe` de `/health` y el Inspector |
| 3 | El servidor MCP no arranca: «Faltan variables de entorno del servidor MCP» | El `.env` del Codespace no existía o estaba sin rellenar (el `.env` no se sube a GitHub) | Copiar el `.env` local (hasta `# Conservado del .env anterior`) y guardar con Ctrl+S |
| 4 | `No module named mcps.trackflow_mcp`, y por eso `502` y `curl` vacíos | El Codespace no estaba en la rama del hito 27 | `git fetch origin && git switch feature/mcp-oauth-tools && git pull && uv sync` |
| 5 | Crear la cuenta de servicio: `An email address must have an @-sign` | Se envió el texto literal del hueco (`TU_EMAIL_DE_SERVICIO`) | Leer email y contraseña del `.env` (sección 4, paso 4) |
| 6 | `bash: .env: line 24: syntax error near unexpected token newline` y `JSONDecodeError` al pedir el token | `source .env` ejecuta el `.env` como bash; `EMAIL_FROM=TrackFlow <onboarding@resend.dev>` rompe (`<` `>`). Las variables quedaban vacías | **No usar `source .env`**: leer cada variable con la función `leer` (sección 4) |
| 7 | mcpsplayground.com: «Connection closed»; en el servidor `Missing Authorization header` → 401 | La web no envía el Bearer token aunque esté puesto (la web está a la venta y parece sin mantenimiento) | Cambiar de cliente: **MCP Inspector** oficial |
| 8 | Reintentos en mcpsplayground.com: ni siquiera llegan al servidor | Seguramente el mismo problema que el 9 (el puerto volvió a ser privado) | Ver 9 |
| 10 | La API no arranca: `tenant/user postgres.<ref> not found` | El proyecto de Supabase estaba **pausado** (plan gratuito, ~7 días sin uso) | Supabase → *Restore project*, esperar a *Active* y rearrancar la API |
| 11 | «No tengo el App ID / App secret del tester» | No caducan (solo caduca el token, 1 h) | Logto → Applications → la app → *Endpoints & Credentials*. Guardarlos en el `.env` como `MCP_TESTER_CLIENT_ID/SECRET` (no los usa el código) |
| 12 | `KeyError: 'result'` al llamar a una tool | Error de protocolo JSON-RPC: `SKU`/`ID` vacío o con texto rompía el JSON | Comprobar `echo "[$SKU]"`; la función `tool` nueva muestra `ERROR DE PROTOCOLO` |
| 9 | MCP Inspector 2.13.0: 401 en `initialize`, sin líneas nuevas en el servidor. Respuesta con `server: Kestrel`, `vssaas-request-id` y **`www-authenticate: tunnel`** | El 401 lo da **el túnel de GitHub**, no el servidor: el puerto 8001 había **vuelto a privado**. El Inspector sí enviaba `authorization` | Ports → 8001 → **Public**, comprobar `/health` desde el PC y reconectar. **Confirmado** (02-01-2027) |
| 13 | El Inspector conecta y desconecta al instante; en DevTools todo da 200 (`connect`, `send`, `disconnect`) | DevTools solo muestra el proxy local del Inspector. El token se rompía al copiarlo de la terminal (saltos de línea visuales dentro del valor) | `echo "Bearer $TOKEN" > /tmp/token.txt && code /tmp/token.txt`, Ctrl+A / Ctrl+C y pegar en *Custom Headers*. Antes, validar el token con `curl` contra la URL pública (debe dar `HTTP 200`) |

**Cómo distinguir de dónde viene un 401:**

| Respuesta | Quién la da | Significado |
|---|---|---|
| `server: Kestrel`, `www-authenticate: tunnel`, cuerpo vacío | Túnel de Codespaces | Puerto **privado** |
| `www-authenticate: Bearer error="missing_auth_header" ... resource_metadata=...` | Tu servidor (MCP Auth) | No llegó el token |
| `... error="invalid_token"` / `invalid_audience` / `invalid_issuer` | Tu servidor (MCP Auth) | Token caducado o para otro recurso |
| En la terminal del servidor no aparece la petición | — | No llegó: puerto privado, URL mala o el cliente falló antes |

---

## 3. Dónde se ejecuta cada cosa

| Símbolo | Dónde | Cómo se reconoce |
|---|---|---|
| 🟦 | Terminal del **Codespace** (VS Code en el navegador) | `@usuario ➜ /workspaces/... $` |
| 🟥 | **PowerShell de tu PC** | `PS C:\...>` |
| 🌐 | Navegador (MCP Inspector) | — |

Terminales del Codespace: **1** = API, **2** = servidor MCP (se quedan ocupadas), **3** = comandos.

---

## 4. Secuencia que funciona (para retomar desde cero)

**1. 🟦 Rama y dependencias**
```bash
git fetch origin && git switch feature/mcp-oauth-tools && git pull && uv sync
ls mcps            # debe aparecer trackflow_mcp
```

**2. 🟦 `.env`.** Copia el `.env` local (hasta `# Conservado del .env anterior`), pégalo y guarda. Comprueba:
```bash
for v in JWT_SECRET_KEY DATABASE_URL MCP_AUTH_ISSUER MCP_RESOURCE_URL MCP_SERVICE_ACCOUNT_EMAIL MCP_SERVICE_ACCOUNT_PASSWORD AGENT_MCP_URL AGENT_MCP_CLIENT_ID AGENT_MCP_CLIENT_SECRET; do
  if grep -qE "^$v=.+" .env; then echo "OK      $v"; else echo "FALTA   $v"; fi
done
```
`MCP_RESOURCE_URL` debe ser `https://<codespace>-8001.app.github.dev/mcp`. Sale de
`echo "https://${CODESPACE_NAME}-8001.${GITHUB_CODESPACES_PORT_FORWARDING_DOMAIN}/mcp"` y debe ser idéntica
al *API identifier* de Logto. Si cambias de Codespace, cambia en los dos sitios.

**3. 🟦 Terminal 1: la API**
```bash
uv run uvicorn services.api.main:app --port 8000
```

**4. 🟦 Terminal 3: variables y cuenta de servicio** (una vez por Codespace)
```bash
leer() { grep -E "^$1=" .env | tail -1 | cut -d= -f2- | tr -d '\r' ; }
MCP_AUTH_ISSUER=$(leer MCP_AUTH_ISSUER); MCP_RESOURCE_URL=$(leer MCP_RESOURCE_URL)
export MCP_SERVICE_ACCOUNT_EMAIL=$(leer MCP_SERVICE_ACCOUNT_EMAIL) MCP_SERVICE_ACCOUNT_PASSWORD=$(leer MCP_SERVICE_ACCOUNT_PASSWORD)
echo "$MCP_AUTH_ISSUER | $MCP_RESOURCE_URL | $MCP_SERVICE_ACCOUNT_EMAIL"

python -c "import json,os; print(json.dumps({'email': os.environ['MCP_SERVICE_ACCOUNT_EMAIL'], 'password': os.environ['MCP_SERVICE_ACCOUNT_PASSWORD'], 'name': 'Servidor MCP'}))" \
  | curl -s -X POST localhost:8000/users -H "Content-Type: application/json" -d @- ; echo
python -c "import json,os; print(json.dumps({'email': os.environ['MCP_SERVICE_ACCOUNT_EMAIL'], 'password': os.environ['MCP_SERVICE_ACCOUNT_PASSWORD']}))" \
  | curl -s -o /dev/null -w "login cuenta de servicio: %{http_code}\n" -X POST localhost:8000/auth/login -H "Content-Type: application/json" -d @-
```
Debe acabar en `login cuenta de servicio: 200`. Que diga «ya registrado» al crearla es normal.

**5. 🟦 Terminal 2: el servidor MCP**
```bash
uv run python -m mcps.trackflow_mcp
```
Debe acabar en `Uvicorn running on http://127.0.0.1:8001`. Si el puerto público da `502` con el servidor
arrancado, pon `MCP_HOST=0.0.0.0` en el `.env` y vuelve a arrancarlo.

**6. 🟦 Puerto público.** Pestaña **Ports** → 8001 → clic derecho → **Port Visibility → Public**.
**Vuelve a comprobarlo cada vez que retomes**: Codespaces puede devolverlo a privado (intento 9).

**7. 🟥 Comprobación desde fuera**
```powershell
curl.exe -i https://<codespace>-8001.app.github.dev/health
```
Debe dar `200`, `{"status":"ok"...}` y `server: uvicorn`. Con `server: Kestrel` el puerto es privado.

**8. 🟦 Terminal 3: token del tester** (App ID y App secret de *MCP Playground tester*; dura 1 h)
```bash
APP_ID="<App ID tester>"; APP_SECRET="<App secret tester>"
RESP=$(curl -s -u "$APP_ID:$APP_SECRET" "$MCP_AUTH_ISSUER/token" -d grant_type=client_credentials \
  -d resource="$MCP_RESOURCE_URL" -d scope="incidents:read incidents:write inventory:read")
TOKEN=$(echo "$RESP" | python -c "import sys,json; print(json.load(sys.stdin).get('access_token',''))")
if [ -n "$TOKEN" ]; then echo "Token OK"; else echo "ERROR: $RESP"; fi
```
Minutos que le quedan:
```bash
python -c "import base64,json,time,sys; p=sys.argv[1].split('.')[1]; p+='='*(-len(p)%4); print(int(json.loads(base64.urlsafe_b64decode(p))['exp']-time.time())//60, 'min')" "$TOKEN"
```

**9. 🟦 Comprobar con `curl`**
```bash
H=(-H "Content-Type: application/json" -H "Accept: application/json, text/event-stream")
curl -si -X POST "$MCP_RESOURCE_URL" "${H[@]}" -d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}' | head -1   # 401
curl -s  -X POST "$MCP_RESOURCE_URL" "${H[@]}" -H "Authorization: Bearer $TOKEN" \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}' | grep -o '"name":"[a-z_]*"'                      # 7 tools
```

**10. 🟥🌐 MCP Inspector** (Node 18 o superior en el PC)
```powershell
npx @modelcontextprotocol/inspector
```
- En la tarjeta del servidor (vale con editar `example-server-default`): URL = `MCP_RESOURCE_URL`,
  transporte **Streamable HTTP**.
- **Settings → Custom Headers → + Add Header**: `Authorization` = `Bearer <token>` (con `Bearer ` delante).
  **No copies el token desde la terminal** (se cuelan saltos de línea, intento 13): 🟦
  `echo "Bearer $TOKEN" > /tmp/token.txt && code /tmp/token.txt`, y en el editor Ctrl+A / Ctrl+C.
- No uses el botón de OAuth.
- Activa el interruptor de la tarjeta. En la terminal 2 deben aparecer `POST /mcp ... 200` y `ListToolsRequest`.
- Si falla, abre el **Network log** del Inspector y mira las *Response headers* con la tabla de la sección 2.

---

## 5. Resultados de la validación externa (02-01-2027)

Cliente: **MCP Inspector 2.13.0** en el PC, contra `https://<codespace>-8001.app.github.dev/mcp` (puerto
público), con el token de *MCP Playground tester* en *Custom Headers*. Numeración de
[hito_27.md](../../hito_27.md), secciones 21.5-21.7. Todas las pruebas dieron el resultado esperado.

| # | Prueba | Resultado |
|---|---|---|
| 1 | Conectar y listar tools | ✅ 7 tools con descripción y esquemas |
| 2 | `create_incident` (category `system_failure`, origin `internal`, branch `central`) | ✅ `status: open` |
| 3 | `get_incident` | ✅ El ticket, `open` |
| 4 | `list_incidents` status `open`, branch `central` | ✅ El ticket aparece |
| 5-6 | `update_incident_status` → `in_progress` → `resolved` | ✅ Cambia el estado |
| 7 | `update_incident_status` → `open` | ✅ `INVALID_TRANSITION` |
| 8 | `get_incident` 999999 | ✅ `NOT_FOUND` |
| 9-10 | `search_inventory_products` y `get_inventory_product` | ✅ Producto con stock |
| 11 (A) | `modify_inventory` `{"current_stock": 0}` | ✅ `INVENTORY_READ_ONLY` |
| B | `search_inventory_products` con `quantity` (con `curl` por la URL pública: el formulario del Inspector no deja añadir campos) | ✅ `INVENTORY_READ_ONLY`, `field: quantity` |
| C | `get_inventory_product` con `current_stock` (ídem) | ✅ `INVENTORY_READ_ONLY`; el stock no cambia |
| 12 | Token de *TrackFlow Agent*: `create_incident` | ✅ `INSUFFICIENT_SCOPE` |
| 13 | Token de *TrackFlow Agent*: `get_incident` | ✅ OK |
| 14 | Sin cabecera `Authorization` | ✅ 401 de MCP Auth (`Missing Authorization header`) |

**Evidencia.** El servidor se arrancó con `uv run python -m mcps.trackflow_mcp 2>&1 | tee /tmp/mcp-audit.log`
y las líneas de auditoría se extraen con:

```bash
grep -E "mcp_tool_call|mcp_inventory_write_rejected|Missing Authorization|invalid_token" /tmp/mcp-audit.log
```

Cada línea dice qué tool, qué cliente (App ID, no es secreto) y con qué resultado. Pégalas aquí debajo
si quieres dejarlas en el repositorio.

Al terminar: puerto 8001 en **Private**, `rm -f /tmp/token*.txt` y Ctrl+C en el Inspector.
