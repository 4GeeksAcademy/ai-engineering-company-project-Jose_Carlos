# `mcps` folder

This folder contains **Model Context Protocol (MCP) Servers** that expose tools, resources, and context to AI models and agents.

Each subfolder inside `mcps/` must correspond to **one specific MCP server** (for example: `database-mcp`, `github-mcp`) and include its own documentation.

- **Main purpose**: to centralize the servers that bridge the gap between AI models and the company's internal systems or data sources.
- **Recommendation**: document the tools and resources exposed by each MCP server.

> _Spanish version: [README.es.md](./README.es.md)._

## Servers

| Folder | What it exposes | Docs |
|---|---|---|
| [`trackflow_mcp/`](./trackflow_mcp/) | Incidents Manager (read, create, change status) and inventory (read-only), protected with OAuth (MCP Auth + Logto) | [README](./trackflow_mcp/README.md) · [hito_27.md](../hito_27.md) |

> Python server folders use underscores (`trackflow_mcp`, not `trackflow-mcp`) so they can be imported as a package (`python -m mcps.trackflow_mcp`).
