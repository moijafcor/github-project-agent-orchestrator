"""
The GitHub token of the MCP connection being served.

Set by OAuthMiddleware for the duration of each authenticated request. MCP tool calls run in
tasks started inside the SSE connection's request, so they inherit the value of the connection
that carries them. Standard library only: scripts/mcp_server.py imports it in every transport.
"""
from contextvars import ContextVar

current_github_token: ContextVar[str | None] = ContextVar("current_github_token", default=None)
