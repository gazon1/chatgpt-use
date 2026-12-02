"""The text tool-call protocol, as the endpoint advertises it.

The implementation lives in `application.tool_protocol`; the HTTP adapter
re-exports it so the protocol stays in one place.
"""

from __future__ import annotations

from ...application.tool_protocol import system_prompt

__all__ = ["system_prompt"]
