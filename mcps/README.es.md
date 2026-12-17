# Carpeta `mcps`

Esta carpeta contiene los **Servidores Model Context Protocol (MCP)** que exponen herramientas, recursos y contexto a los modelos y agentes de IA.

Cada subcarpeta dentro de `mcps/` debe corresponder a **un servidor MCP concreto** (por ejemplo `database-mcp`, `github-mcp`) e incluir su propia documentación.

- **Propósito principal**: centralizar los servidores que actúan como puente entre los modelos de IA y los sistemas internos o fuentes de datos de la compañía.
- **Recomendación**: documenta las herramientas y recursos que expone cada servidor MCP.

## Servidores

| Carpeta | Qué expone | Documentación |
|---|---|---|
| [`trackflow_mcp/`](./trackflow_mcp/) | Incidents Manager (consultar, crear, cambiar estado) e inventario (solo lectura), con OAuth (MCP Auth + Logto) | [README](./trackflow_mcp/README.md) · [hito_27.md](../hito_27.md) |

> Las carpetas de servidores escritos en Python usan guion bajo (`trackflow_mcp`, no `trackflow-mcp`) para poder importarse como paquete (`python -m mcps.trackflow_mcp`).
