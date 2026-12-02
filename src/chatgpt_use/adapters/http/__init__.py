"""The HTTP adapter: the Anthropic-compatible endpoint.

The endpoint is an incoming adapter: it serves the application layer, so it may
import the application and the domain, and it never imports the CLI, the
composition root, the browser adapter or the tools adapter.

`app.create_app` is the Litestar application (issue #19); `transport` is the
HTTP itself — the body limit, the bearer check, the disconnect and the error
bodies; `anthropic` maps a request to a prompt and an answer back to Anthropic's
shapes; `tool_protocol` is the text tool-call protocol that turns a request's
tools into a prompt.
"""

from __future__ import annotations

from .app import (
    MAX_BODY_BYTES,
    MESSAGE_ID,
    MODEL_ENTRY,
    MODEL_ID,
    STREAMING_NOTE,
    UNSUPPORTED,
    WhatAnswers,
    create_app,
    sse_body,
)

__all__ = [
    "MAX_BODY_BYTES",
    "MESSAGE_ID",
    "MODEL_ENTRY",
    "MODEL_ID",
    "STREAMING_NOTE",
    "UNSUPPORTED",
    "WhatAnswers",
    "create_app",
    "sse_body",
]
