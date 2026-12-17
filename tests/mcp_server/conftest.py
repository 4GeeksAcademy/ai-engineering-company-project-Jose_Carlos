"""Las fixtures del servidor MCP están en support.py (las comparten los evals del agente)."""

from tests.mcp_server.support import (  # noqa: F401 - importarlas las registra como fixtures
    agent_via_mcp,
    api_state,
    call,
    inventory,
    logto_jwks,
    mcp_server,
    mcp_session,
    mint_token,
)
