# ADR 0003 — the type checker is `ty`

- **Status:** accepted
- **Date:** 2026-12-05
- **Issue:** #54
- **Supersedes:** the "Types" rows of ADR 0001 (they named `basedpyright`).

## Context

ADR 0001 chose `basedpyright` as the type checker: a fork of Pyright, strict
enough to keep the layers honest, fast enough to sit in the gate. Issue #54
asks for Astral's `ty` instead — the checker written in Rust by the team
behind `ruff`, and the one the Python ecosystem is moving toward.

The question this ADR answers: **is `ty` a better gate than what we have,
and if so, what does the swap cost?**

## Decision

**`ty` is the only Python type checker in this repository.** `basedpyright`
is gone: it is not a dependency, not a configuration block, not a gate step
and not a name in the docs.

- **Pinned by `uv.lock`**, like every other Python package: `ty==1.2.0`.
  There is no floating `ty` and no second toolchain beside it.
- **Configured in `[tool.ty]`** in `pyproject.toml`: `src` and `tests/python`
  are checked, and the assumed Python version is 3.12 — the version the
  project requires and CI runs.
- **The gate step is `ty check`.** `hk.pkl` runs
  `mise exec -- uv run --locked ty check` where it used to run
  `basedpyright`; `mise run check` is still the canonical command, and CI
  still runs that one command.
- **No baseline file.** `ty` reported 224 diagnostics on the first run. Every
  one of them was fixed in the code, not parked in a baseline: the point of
  the swap is a stricter gate, and a baseline would have thrown that away.
- **Suppressions are narrow and typed.** `ty` reads `# ty: ignore[rule]`, not
  mypy's `# type: ignore[code]`, so the 219 existing comments were either
  converted to the rule `ty` actually reports or removed where `ty` does not
  report anything. Blanket ignores are not used.
- **The ASGI boundary is typed, not silenced.** The MCP adapter wraps the
  SDK's application in its own middleware, so the callable contract between
  the middleware and the app it wraps is an architectural boundary, not an
  implementation detail. It is spelled with the ASGI types the stack already
  ships (`starlette.types`: `ASGIApp`, `Scope`, `Receive`, `Send`) — no
  `not-callable` suppression survives.

## What the migration actually fixed

`ty` is not a stricter `basedpyright` in every direction; it is a different
checker, and it found different things. The fixes are the record of the
difference:

| Site | What `ty` found | The fix |
|---|---|---|
| `infrastructure/receipts.py` (54 diagnostics) | `Receipt(**{**_fields(receipt), ...})` widens every field to `Any`, so each argument was mistyped | `dataclasses.replace()`, which keeps the field types; the `_fields` helper is gone |
| `domain/structured.py` | `jsonschema.Draft202012Validator` is a *variable* of type `type[Validator]`, and a variable cannot be a type | the field is typed with the `jsonschema.protocols.Validator` protocol |
| `adapters/tools/filesystem.py` | the method `list` shadows the builtin `list` inside the class body, so `tuple[list[str], ...]` named the method | a module-level alias for the entry tuple |
| `application/lifecycle.py`, `infrastructure/{conversations,filelock,lifecycle}.py`, `adapters/mcp/remote.py` (and three test sites) | `@contextmanager` annotated `-> Iterator[...]` is deprecated | `Generator[...]` / `AsyncGenerator[...]` |
| `adapters/mcp/remote.py`, `adapters/mcp/oauth.py` | the ASGI `app` attributes were typed `object`, so `await self.app(...)` was not callable — a finding that was first silenced with `# ty: ignore[not-callable]` and only later fixed for real | the applications, the middleware and the composition root are typed with `starlette.types`: `PathAlias`, `BodyLimit`, `TokenGate` and `OAuthApp` take an `ASGIApp`, `build_app` returns one, `build_server` takes one, and the five `not-callable` suppressions and the three `invalid-argument-type` ones are gone |
| `tests/python/test_descriptor_api.py`, `test_review_round_seven.py` | `assert traversal.complete` asserted a *classmethod* — always true, so the assertion was vacuous | `assert traversal.state is TraversalState.complete` |
| `tests/python/test_tools.py` | the git output cap was assigned in place, against a `Literal` | `monkeypatch.setattr` |

## Consequences

- One checker, one config block, one gate step. `ty` replaces `basedpyright`
  completely: there is no period where both run.
- The gate is a Rust binary, so it is faster than what it replaced; the
  check is no longer the slowest step of `mise run check`.
- `ty`'s diagnostics are not mypy's. A `# type: ignore[arg-type]` in the code
  meant nothing to `ty`, so the comments were rewritten to the rules `ty`
  reports — and the ones that were no longer needed were deleted.
- `ty` has no anyio backend yet. That does not matter here: it checks
  types, not the runtime.
- The middleware in the MCP adapter now has to keep the ASGI contract to
  compile: an app that is not callable is a type error, and a test fake that
  does not speak the contract is a type error too. The boundary is checked
  instead of documented.

## Rejected

- **Keeping `basedpyright` alongside `ty`** — two checkers disagree about the
  same code, and the slower one becomes the one people run.
- **A diagnostic baseline** — the 224 findings were all fixable, and a
  baseline is a way of never fixing them.
- **Blanket `# type: ignore`** — it silences the next finding on the line too.