"""Three MCP servers: documents, regulatory graph, ticketing.

Each one is a standalone process started with ``python -m
agentmesh.mcp_servers.<name>`` and spoken to over stdio. They do not import
the agents, and the agents reach them only through the MCP client in
``agentmesh.mcp_client`` - so the tool boundary in the architecture diagram is
a real process boundary, not a function call.
"""
