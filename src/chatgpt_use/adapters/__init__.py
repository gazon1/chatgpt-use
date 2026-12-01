"""The adapter layer: the code that talks to the world outside the project.

Each adapter owns one outside thing — the browser, the tools, the MCP
servers, the HTTP endpoint — and may import `domain` and `infrastructure`.
The adapters never import `cli`: the composition root wires them.
"""
