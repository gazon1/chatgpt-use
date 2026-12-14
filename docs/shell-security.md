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

## The path check is static, not race-free

`write_file`, `edit_file` and `read_file` confine the path to the workspace.
That check is real, and it is **not** an atomic sandbox:

- it resolves the path (`Path.resolve`) and compares the result against the
  workspace root, so a symlink that leaves the workspace, a `..` component and
  an absolute path out of tree are all refused;
- the file operation happens *afterwards* — `mkdir`, `open`, `stat`,
  `os.replace` — so a process that can write to the workspace can swap a
  component for a symlink in between. Closing that needs dirfd-relative
  operations with `O_NOFOLLOW` and an inode check on every hop, which is a
  different piece of work and is not claimed here.

**The threat model, stated plainly:** the check protects against the paths a
model *asks for* — traversal, an out-of-tree link, an absolute path — not
against another process racing the filesystem while a tool runs. If a caller
can write into the workspace concurrently, treat the confinement as advisory.

Two properties do hold whatever the race does:

- `write_file` writes through a temp file and `os.replace`, so a failed write
  leaves the old file intact rather than half-written;
- a write never goes *through* an outward symlink: the outward link is refused
  at resolve time, and an inward one resolves to a path the check approved.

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

## `grep` runs ripgrep, and ripgrep is required

The `grep` tool shells out to `ripgrep`: it is faster, streams instead of
loading files whole, and bounds a pathological regex with a deadline where
Python's `re` would not.

It is invoked with `--no-ignore --hidden --text` so it matches what the Rust
reference does: `rg` by default skips `.gitignore`d paths, hidden files and
binaries, and a port that quietly stopped searching `.venv` or `build/` would be
a different tool.

There is no second implementation. A bounded Python walk used to stand in for
a missing `rg`, but it searched by PATH — it checked a name, then opened it,
and a symlink swapped in between the two was followed. A search tool must not
have that shape, so the fallback is gone.

**ripgrep is a REQUIRED dependency** (pinned in `mise.toml`). When it is
missing, `grep` does not quietly search less: the call fails with an error
that says what is missing —

    grep: ripgrep is required and was not found. Install it
    (https://github.com/BurntSushi/ripgrep#installing) or point CHATGPT_USE_RG
    at the executable.

`CHATGPT_USE_RG` names the executable, for a machine where `rg` is not on
`PATH`.

This does not change the isolation story: the search is still confined to the
workspace, and a symlink out of it is not followed. `grep` is a read-only tool
and never a way to execute anything.

## The persistent terminal keeps two files, and they are private

The MCP server runs one persistent terminal: `bash` calls in that server
share a working directory and an exported environment. The state is TWO FILES
under the server's own state directory - `cwd` and `env` - and nothing else:
there is no long-lived shell, and every command is a fresh `sh` process that
restores the two files, runs, and saves them again.

The `env` file holds the EXPORTED ENVIRONMENT, which in the `dangerous` mode
carries every secret the server inherited. So the state directory is made
owner-only (0700) before anything is written into it, the two files are
written with a umask that leaves nobody but the owner able to read them
(0600), and a state directory that is not private is refused rather than
used.

The state directory reaches the shell as DATA, in one reserved environment
variable (`CHATGPT_USE_SHELL_STATE_DIR`), and the shell program that reads it
is a static script: nothing dynamic is interpolated into shell source. The
variable is taken out of the environment before the command runs, so it never
reaches the command and never becomes one of the user's exports - a value the
user exports under that name is kept aside and put back, and it never decides
where the state lives.

## What would make it a sandbox

Real isolation is an OS concern, not a string-matching one: `bubblewrap` on
Linux with a filesystem allowlist and a network policy. That is not implemented. Until it is, this document is the honest
statement of the boundary, and the modes above are UX and approval, not
containment.

Tracked as a follow-up on issue #17.
