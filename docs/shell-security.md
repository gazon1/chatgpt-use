# What the shell modes do, and what they do not

`chatgpt-use` runs local tools for a model. Two of them can change the machine:
`write_file`/`edit_file`, and `bash`. This note says exactly what the
permission layer stops, so nobody mistakes it for a sandbox.

## The three modes

`contract.json` → `tools.bash_policy.rules` fixes them:

| Mode | What is blocked |
|---|---|
| `safe` | destructive patterns, network commands, command substitution (`$(…)`, backticks) |
| `trusted` | destructive patterns |
| `dangerous` | nothing |

Every mode except `dangerous` also runs the child with an environment rebuilt
without secret-looking names (`*TOKEN*`, `*SECRET*`, `AWS_*`, …).

## These are denylists, not isolation

**`safe` and `trusted` do not isolate the machine from a malicious command.**
They stop known-destructive shapes and known network tools, by string match, on
the command line the model wrote. That is a guard rail for a cooperative model
and a mistake-prone one — it is not a security boundary.

Concretely, all of these pass `safe`:

- `python -c 'import urllib.request; …'` — network access without `curl`
- `make` — whatever the `Makefile` says
- `sh script.sh` — whatever the script says
- `cat ~/.ssh/id_ed25519` — reading any file the user can read

And the secret-env filter does not protect credentials: a process that can read
the filesystem can read `~/.aws/credentials`, a `.env`, or a key file. The
filter only removes values that were already exported into its environment.

**Treat `dangerous` as "I am giving this model a terminal as me."** It inherits
the full environment and gates nothing.

## The remote MCP server

The remote `mcp` server authenticates the *client*: a shared token proves the
caller knows the secret. It does **not** restrict what an authenticated caller
can then do. With `--profile full` the server runs tools with auto-approve on
(there is no human in the loop to ask), so anyone with the URL and the token
gets `write_file`, `edit_file` and `bash` — i.e. a shell on the machine.

So:

- **`--profile read-only` is the default, and the only profile to expose through
  a tunnel.** It offers `read_file`, `list_dir`, `grep`, and the git read
  verbs; `write_file`/`edit_file`/`bash` answer with the contract's refusal.
- **`--profile full` belongs on a trusted, non-exposed setup.** Do not tunnel
  it. `dangerous` on top of that is a deliberately unrestricted shell.
- The token is one shared secret, compared in constant time. Rotate it with
  `chatgpt-use init --force` if it may have leaked.

The server prints its effective profile at startup so the operator can see what
it is actually offering.

## What would make it a sandbox

Real isolation is an OS concern, not a string-matching one: `bubblewrap` on
Linux (`sandbox-exec` on macOS) with a filesystem allowlist and a network
policy. That is not implemented. Until it is, this document is the honest
statement of the boundary, and the modes above are UX and approval, not
containment.

Tracked as a follow-up on issue #17.
