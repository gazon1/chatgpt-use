"""The MCP adapter: the MCP server that exposes the use cases.

The server is an incoming adapter: it serves the application layer, so it may
import the application and the domain, and it never imports the CLI, the
composition root, the browser adapter or the tools adapter. The server itself
lands with issue #18; the import direction it obeys is fixed here.
"""

from __future__ import annotations

__all__: list[str] = []
