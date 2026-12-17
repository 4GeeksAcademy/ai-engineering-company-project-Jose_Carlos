"""Servidor MCP de TrackFlow (hito 27): el Incidents Manager y el inventario como tools MCP.

    uv run python -m mcps.trackflow_mcp            # arranca en MCP_HOST:MCP_PORT (por defecto 127.0.0.1:8001)

Piezas (cada una en su módulo):

    config.py      variables de entorno → Settings (falla al arrancar si falta algo, con un mensaje claro)
    scopes.py      los scopes OAuth y qué scope exige cada tool (mínimo privilegio, denegar por defecto)
    errors.py      los códigos de error estables que ve un cliente (INSUFFICIENT_SCOPE, NOT_FOUND...)
    api_client.py  el cliente HTTP de la API de TrackFlow (cuenta de servicio; el inventario, solo GET)
    tools.py       las 7 tools: nombre, descripción, esquemas de entrada/salida y annotations
    auth.py        MCP Auth (mcpauth): Protected Resource Metadata + validación del JWT de Logto
    server.py      la app Starlette: /.well-known/oauth-protected-resource/mcp y /mcp (Streamable HTTP)

Ver mcps/trackflow_mcp/README.md (catálogo de tools, scopes y errores) y hito_27.md (el porqué).
"""
