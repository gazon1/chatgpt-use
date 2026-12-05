"""The adapter layer: the code that talks to the world outside the project.

Each adapter owns one outside thing — the browser, the local tools, the
git facade, the process runner, the token store, the MCP server, the HTTP
endpoint — and every adapter may import `domain` and the
root. What else it may import is its own row of the boundary map:
`adapters/browser` also reaches `infrastructure`, `adapters/tools` also
reaches `application.ports` (the interfaces it implements, never a use
case), `adapters.git` and the shared bounded capture `adapters.process.output`.
The adapters never import `cli`: the composition root wires them.
"""
