"""doc-convert-mcp: document conversion MCP server + REST API."""

__version__ = "0.1.0"

#: MCP ``serverInfo.version`` reported on initialize. Pinned explicitly:
#: without it FastMCP falls back to a runtime-derived value that drifted
#: from the Official MCP Registry listing (registry 4.1.4 vs live 4.1.2,
#: verified 2026-12-04). Bump together with each registry publish.
SERVER_VERSION = "4.1.4"
