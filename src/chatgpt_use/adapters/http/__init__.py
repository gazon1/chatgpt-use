"""The HTTP adapter: the Anthropic-compatible endpoint.

The endpoint is an incoming adapter: it serves the application layer, so it may
import the application and the domain, and it never imports the CLI, the
composition root, the browser adapter or the tools adapter. The endpoint
itself lands with issue #19; the import direction it obeys is fixed here.
"""

from __future__ import annotations

__all__: list[str] = []
