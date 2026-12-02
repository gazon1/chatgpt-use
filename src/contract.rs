//! The frozen public behavior contract (issue #13).
//!
//! Everything a machine caller can observe is captured in ONE machine-readable
//! file, `docs/contract/contract.json`: the CLI tree, the JSON envelopes, the
//! status strings, the exit codes, the receipt lifecycle, the delegation
//! packet, the tool schemas, both MCP surfaces, the Anthropic-compatible
//! endpoint and the OAuth flow.
//!
//! The snapshot is GENERATED FROM THE CODE, never hand-written, so it cannot
//! drift: the test at the bottom compares it with the checked-in file and fails
//! when the public surface changes. That failure is the point — a change to the
//! surface must be a deliberate change to the contract.
//!
//! The file is language-neutral on purpose: the Python port (see
//! `docs/adr/0001-python-migration.md`) reads the same JSON as its parity
//! target, so the two implementations are compared against one artifact
//! instead of against prose.

use clap::CommandFactory;
use serde_json::{json, Value};

pub mod corpus;

/// Bumped when the SHAPE of the contract file changes (not when the surface does).
pub const CONTRACT_VERSION: u32 = 1;

/// The whole public surface, as one JSON value.
pub fn snapshot() -> Value {
    json!({
        "contract_version": CONTRACT_VERSION,
        "package": {
            "name": env!("CARGO_PKG_NAME"),
            "version": env!("CHATGPT_USE_VERSION"),
        },
        "cli": cli_tree(),
        "errors": error_kinds(),
        "exit_codes": exit_codes(),
        "envelopes": envelopes(),
        "receipts": receipts(),
        "delegation": delegation(),
        "tools": tools(),
        "mcp": mcp(),
        "serve": serve(),
        "oauth": oauth(),
        "paths": paths(),
        "environment": environment(),
        "output": output(),
    })
}

// ---------------------------------------------------------------------------
// The CLI surface
// ---------------------------------------------------------------------------

/// The clap tree: every command, every flag, every default.
fn cli_tree() -> Value {
    let root = crate::cli::Cli::command();
    json!({
        "name": root.get_name(),
        "version": root.get_version().unwrap_or_default(),
        "about": root.get_about().map(|s| s.to_string()),
        "commands": root.get_subcommands().map(command_json).collect::<Vec<_>>(),
    })
}

fn command_json(cmd: &clap::Command) -> Value {
    json!({
        "name": cmd.get_name(),
        "about": cmd.get_about().map(|s| s.to_string()),
        "aliases": cmd.get_visible_aliases().collect::<Vec<_>>(),
        "args": cmd
            .get_arguments()
            .filter(|a| !a.is_hide_set())
            .map(|a| arg_json(cmd.get_name(), a))
            .collect::<Vec<_>>(),
        "subcommands": cmd.get_subcommands().map(command_json).collect::<Vec<_>>(),
    })
}

/// The default a flag really gets when the caller omits it, when that is not
/// the clap default.
///
/// The port has to reproduce these. `--session` with no value is not "no
/// session", it is the shared `chatgpt-web` session; `work` without
/// `--timeout` gets 1200 seconds, not 300.
fn effective_default(command: &str, id: &str) -> Option<Value> {
    let entry = match (command, id) {
        // `work` needs a non-Pro model for the connector, and minutes per turn.
        ("work", "model") => json!({
            "value": crate::cmd::work::WORK_MODEL,
            "meaning": "the connector needs a non-Pro model",
        }),
        ("work", "timeout") => json!({
            "value": crate::cmd::work::WORK_TIMEOUT_FLOOR.to_string(),
            "meaning": "raised to at least this many seconds: building and testing take minutes",
        }),
        // Every command that opens a channel shares ONE ChatGPT window.
        (_, "session") => json!({
            "value": crate::channel::DEFAULT_SESSION,
            "meaning": "the shared chrome-use session; every run reuses ONE ChatGPT window",
        }),
        (_, "model") => json!({
            "value": Value::Null,
            "meaning": "the account's current Intelligence level; the picker is left alone",
        }),
        // The tools run where the caller stands.
        (_, "cwd") => json!({
            "value": Value::Null,
            "meaning": "the current working directory",
        }),
        // `init` saved it; `mcp` loads it when the flag is absent.
        ("mcp", "token") => json!({
            "value": Value::Null,
            "meaning": "the token `chatgpt-use init` saved in ~/.chatgpt-use/auth.json",
        }),
        ("mcp", "skills_dir") => json!({
            "value": Value::Null,
            "meaning": "~/.claude/skills; an empty string disables skill discovery",
        }),
        ("refresh", "url") => json!({
            "value": crate::cmd::refresh::DEFAULT_SETTINGS_URL,
            "meaning": "the Connectors settings page",
        }),
        // The switch is off, but stdin is still read when it is a pipe.
        ("ask", "stdin") => json!({
            "value": false,
            "meaning": "auto: stdin is read as context when it is not a terminal and data arrives \
                        within a few seconds",
        }),
        _ => return None,
    };
    Some(entry)
}

fn arg_json(command: &str, arg: &clap::Arg) -> Value {
    let id = arg.get_id().as_str();
    // A switch with no clap default is off, not "unset".
    let default = match arg.get_default_values().first() {
        Some(v) => Some(v.to_string_lossy().to_string()),
        None if matches!(arg.get_action(), clap::ArgAction::SetTrue) => Some("false".to_string()),
        None => None,
    };
    json!({
        "id": id,
        "long": arg.get_long(),
        "short": arg.get_short().map(|c| c.to_string()),
        "value_name": arg.get_value_names().and_then(|v| v.first().map(|s| s.to_string())),
        "required": arg.is_required_set(),
        "action": format!("{:?}", arg.get_action()),
        "default": default,
        "effective_default": effective_default(command, id),
        "possible_values": arg
            .get_possible_values()
            .iter()
            .map(|v| v.get_name().to_string())
            .collect::<Vec<_>>(),
        "help": arg.get_help().map(|h| h.to_string()),
    })
}

/// The rendered `--help` of every command, plus `--version`.
///
/// The prose is informative, not normative: the flags, defaults and exit codes
/// are the contract. The port may word its help differently.
pub fn help_text() -> String {
    let mut root = crate::cli::Cli::command();
    let mut out = String::new();
    out.push_str(&format!(
        "$ chatgpt-use --version\n{}\n",
        root.render_version()
    ));
    out.push_str(&format!("$ chatgpt-use --help\n{}\n", root.render_help()));
    let subs: Vec<clap::Command> = root.get_subcommands().cloned().collect();
    for mut cmd in subs {
        let name = cmd.get_name().to_string();
        out.push_str(&format!(
            "$ chatgpt-use {} --help\n{}\n",
            name,
            cmd.render_help()
        ));
    }
    out
}

// ---------------------------------------------------------------------------
// Errors, statuses, exit codes
// ---------------------------------------------------------------------------

/// Every typed failure: its machine kind and the status it maps to.
fn error_kinds() -> Value {
    let kinds: Vec<Value> = crate::channel::ALL_KINDS
        .iter()
        .map(|k| {
            json!({
                "kind": k.as_str(),
                "status": k.status(),
                "variant": format!("{k:?}"),
            })
        })
        .collect();
    json!({
        "kinds": kinds,
        "submitted": ["no", "yes", "unknown"],
        "note": "kind and status are different vocabularies: the kind names the failure, \
                 the status is what the envelope says. `duplicate_request` maps to status \
                 `duplicate`; `submit_unknown` maps to status `incomplete`.",
    })
}

/// The status -> exit code table a shell caller branches on.
fn exit_codes() -> Value {
    let statuses = [
        "completed",
        "schema_violation",
        "unparseable",
        "incomplete",
        "unavailable",
        "busy",
        "schema_error",
        "duplicate",
        "submission_unknown",
        "cancelled",
        "cancel_requested",
        "failed",
        "unknown",
        "already_finished",
    ];
    let mut map = serde_json::Map::new();
    for s in statuses {
        map.insert(s.to_string(), json!(crate::structured::exit_code(s)));
    }
    json!({
        "by_status": Value::Object(map),
        "reserved": {
            "2": "usage error (clap)",
            "1": "any other failure, including the `failed` status and an unhandled error",
        },
        "note": "`cancel` exits 0 for both `cancelled` and `already_finished`; read `status`.",
    })
}

// ---------------------------------------------------------------------------
// The JSON envelopes
// ---------------------------------------------------------------------------

/// One example of every envelope a machine caller can receive.
fn envelopes() -> Value {
    let schema = crate::structured::Schema::from_value(json!({
        "type": "object",
        "required": ["status"],
        "properties": {"status": {"type": "string"}},
    }))
    .expect("the contract schema compiles");

    let busy: anyhow::Error =
        crate::channel::ChannelError::new(crate::channel::ErrorKind::Busy, "the window is busy")
            .into();
    let incomplete: anyhow::Error = crate::channel::ChannelError::new(
        crate::channel::ErrorKind::Incomplete,
        "the reply did not finish",
    )
    .with_submitted(crate::channel::Submitted::Yes)
    .into();

    json!({
        "ask_json": {
            "completed": crate::cmd::ask::plain_envelope("the answer"),
            "failed": crate::structured::failure(&anyhow::anyhow!("the context file could not be read")),
            "busy": crate::structured::failure(&busy),
        },
        "ask_output_schema": {
            "completed": crate::structured::evaluate(Ok(r#"{"status":"ok"}"#.to_string()), &schema),
            "schema_violation": crate::structured::evaluate(Ok(r#"{"status":7}"#.to_string()), &schema),
            "unparseable": crate::structured::evaluate(Ok("not json at all".to_string()), &schema),
            "schema_error": crate::structured::schema_error("cannot read schema /tmp/x.json: no such file"),
            "failed": crate::structured::failure(&incomplete),
        },
        "status": crate::cmd::status::contract_envelope(),
        "resume": crate::cmd::resume::contract_envelopes(),
        "cancel": crate::cmd::cancel::contract_envelopes(),
        "notes": [
            "`ask --json` prints exactly one JSON line on stdout.",
            "`ask --mode plan|review|debug|research --json` prints a delegation packet, not an envelope.",
            "`status` prints the receipt's fields, not a `status`/`error` envelope; a failure is \
             reported on stderr with exit 1.",
            "`resume` and `cancel` always carry `request_id`.",
        ],
    })
}

// ---------------------------------------------------------------------------
// Receipts
// ---------------------------------------------------------------------------

/// The receipt lifecycle: fields, states, and what `status` reports.
fn receipts() -> Value {
    use crate::receipt::{live_state, Receipt};

    let mut states = Vec::new();
    for state in ["accepted", "submitted", "completed", "failed"] {
        for alive in [true, false] {
            let mut r = Receipt::accepted("example");
            r.state = state.to_string();
            r.submitted = if state == "submitted" {
                "yes".into()
            } else {
                "no".into()
            };
            states.push(json!({
                "receipt_state": state,
                "owner_alive": alive,
                "reported_state": live_state(&r, |_| alive),
            }));
        }
    }
    // A receipt that recorded a reply but whose owner died afterwards.
    let mut r = Receipt::accepted("example");
    r.state = "accepted".into();
    r.outcome = Some("completed".into());
    states.push(json!({
        "receipt_state": "accepted",
        "owner_alive": false,
        "reported_state": live_state(&r, |_| false),
        "note": "a reply was recorded, so the request did complete",
    }));

    let mut sample = Receipt::accepted("example");
    sample.created_at = 0;
    sample.updated_at = 0;
    sample.pid = 0;

    json!({
        "fields": serde_json::to_value(&sample).unwrap(),
        "states": states,
        "id_rules": {
            "alphabet": "letters, digits, '.', '_', '-'",
            "max_length": 128,
            "must_not_start_with": ".",
        },
        "may_send_rule": "only a receipt with state `failed` and submitted `no` frees its id; \
                          everything else is a duplicate and must not be sent again",
        "submission_semantics": {
            "no": "the prompt never reached ChatGPT — safe to retry",
            "yes": "the prompt reached ChatGPT — never resend",
            "unknown": "it may have reached ChatGPT — never resend",
        },
    })
}

// ---------------------------------------------------------------------------
// Delegation packets
// ---------------------------------------------------------------------------

/// The delegation packet and the prompt that asks for it.
fn delegation() -> Value {
    use crate::delegation::{Mode, Verdict};

    let example = crate::delegation::DelegationPacket {
        goal: "Add a --json flag to the status command.".into(),
        summary: vec!["`status` prints one JSON line.".into()],
        plan: vec![crate::delegation::PlanStep {
            step: 1,
            action: "Print the envelope as JSON".into(),
            target: "src/cmd/status.rs".into(),
            success_criteria: "the output parses as JSON".into(),
        }],
        risks: vec!["callers that parse the old text output break".into()],
        tests: vec!["cargo test --test contract".into()],
        acceptance: vec!["`status <id>` prints JSON".into()],
        do_not_do: vec!["do not change the exit codes".into()],
        verdict: Verdict::Proceed,
    };

    let mut prompts = serde_json::Map::new();
    for mode in [
        Mode::Ask,
        Mode::Plan,
        Mode::Review,
        Mode::Debug,
        Mode::Research,
    ] {
        let name = clap::ValueEnum::to_possible_value(&mode)
            .expect("every mode is a value")
            .get_name()
            .to_string();
        prompts.insert(
            name,
            json!(crate::delegation::build_prompt(
                mode,
                "Add a --json flag to the status command.",
                ""
            )),
        );
    }

    json!({
        "modes": ["ask", "plan", "review", "debug", "research"],
        "verdicts": ["proceed", "revise", "blocked"],
        "packet": serde_json::to_value(&example).unwrap(),
        "packet_fields": {
            "goal": "string, required",
            "summary": "array of strings",
            "plan": "array of {step, action, target, success_criteria}",
            "risks": "array of strings",
            "tests": "array of strings",
            "acceptance": "array of strings",
            "do_not_do": "array of strings",
            "verdict": "proceed | revise | blocked",
        },
        "prompts": Value::Object(prompts),
        "rules": [
            "exactly one fenced ```json block, no prose around it",
            "`ask` mode asks for plain text, not a packet",
            "the parser tolerates surrounding prose and a fenced block",
        ],
    })
}

// ---------------------------------------------------------------------------
// Local tools
// ---------------------------------------------------------------------------

/// The tool catalog, the read-only split, and the bash permission policy.
fn tools() -> Value {
    let specs = crate::tools::builtin_specs();
    json!({
        "catalog": specs
            .iter()
            .map(|s| json!({
                "name": s.name,
                "description": s.description,
                "input_schema": s.input_schema,
                "read_only": crate::tools::is_read_only(&s.name),
            }))
            .collect::<Vec<_>>(),
        "profiles": {
            "read-only": "read_file, list_dir, grep, git_status, git_diff, git_log, git_show, git_blame, list_skills, read_skill",
            "full": "every tool in the catalog",
        },
        "permission_modes": ["safe", "trusted", "dangerous"],
        "bash_policy": {
            "destructive_patterns": crate::tools::DESTRUCTIVE_PATTERNS,
            "network_commands": crate::tools::NETWORK_COMMANDS,
            "secret_env_markers": crate::tools::SECRET_ENV_MARKERS,
            "rules": [
                "dangerous: no gating at all",
                "trusted: destructive patterns are blocked",
                "safe: destructive patterns, network commands and command substitution are blocked",
                "every mode except dangerous: the child's environment is rebuilt without secret-looking names",
                "only `bash` is permission-gated; write_file and edit_file ask for approval instead",
            ],
        },
        "result": {
            "shape": {"id": "string", "ok": "bool", "content": "string"},
            "max_chars": 20000,
            "truncation_note": "…[output truncated: N characters, showing the first 20000. Narrow it: grep -n a pattern, head / tail, sed -n 'a,bp', or read_file with offset/limit.]",
        },
        "mcp_result": {
            "shape": {"content": [{"type": "text", "text": "string"}], "isError": "bool"},
        },
    })
}

// ---------------------------------------------------------------------------
// MCP
// ---------------------------------------------------------------------------

fn mcp() -> Value {
    json!({
        "http_server": crate::cmd::mcp::contract(),
        "stdio_server": crate::cmd::agent_mcp::contract(),
    })
}

// ---------------------------------------------------------------------------
// The Anthropic-compatible endpoint
// ---------------------------------------------------------------------------

fn serve() -> Value {
    json!({
        "endpoint": crate::cmd::serve::contract(),
    })
}

// ---------------------------------------------------------------------------
// OAuth
// ---------------------------------------------------------------------------

fn oauth() -> Value {
    json!({
        "discovery": crate::oauth::discovery_document("http://localhost:8788"),
        "protected_resource": crate::oauth::protected_resource_document("http://localhost:8788"),
        "registration": crate::oauth::contract_registration(),
        "token_response": {
            "access_token": "<opaque>",
            "token_type": "Bearer",
            "expires_in": 3600,
            "scope": "mcp",
        },
        "pkce": {
            "method": "S256",
            "example_verifier": "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk",
            "example_challenge": crate::oauth::pkce_s256_challenge("dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"),
        },
        "lifetimes": {"authorization_code_secs": 600, "access_token_secs": 3600},
        "note": "OAuth state is process-local: clients and codes do not survive a restart.",
    })
}

// ---------------------------------------------------------------------------
// Paths and environment
// ---------------------------------------------------------------------------

fn paths() -> Value {
    json!({
        "home": "$HOME on unix; $USERPROFILE or $HOMEDRIVE+$HOMEPATH on windows; \
                 the current directory when no home directory can be found",
        "state_dir": "~/.chatgpt-use",
        "ledger": "~/.chatgpt-use/ledger.jsonl",
        "receipts": "~/.chatgpt-use/requests/<id>.json",
        "cancel_marker": "~/.chatgpt-use/requests/<id>.<token>.cancel",
        "throttle": "~/.chatgpt-use/throttle.json",
        "auth": "~/.chatgpt-use/auth.json",
        "projects": "~/.chatgpt-use/projects.json",
        "conversations": "~/.chatgpt-use/conversations/<name>.json",
        "surface_lock": "~/.chatgpt-web.lock",
        "update_check_cache": "${XDG_CACHE_HOME:-~/.cache}/chatgpt-use/update-check.json",
        "note": "the surface lock deliberately lives outside the state directory: it guards the \
                 shared ChatGPT surface, which other tools lock too.",
    })
}

/// Where each command's result goes, and what it writes to disk.
///
/// This is normative: `CLI.md` presents it in prose, but the JSON is what the
/// port is tested against. A caller that pipes stdout depends on the split, and
/// a Python `status` that wrote a cache would be a different tool.
///
/// `stdout` is what a caller may parse. `stderr` is progress and diagnostics.
/// `writes` names the state a command may create; `none` means it must not
/// create anything, which is the one thing `status` promises.
fn output() -> Value {
    json!({
        "rule": "stdout carries the result and nothing else; progress, warnings and errors go \
                 to stderr. A caller may pipe stdout without filtering it.",
        "process_wide": {
            "update_check": "Before dispatching a command, every command except `upgrade` may \
                             read and write the update-check cache at paths.update_check_cache \
                             and may fetch the release list once a day. This happens before the \
                             command runs, so it applies even to `status`. CI, \
                             CHATGPT_USE_NO_UPDATE_CHECK or USE_NO_UPDATE_CHECK suppress it.",
            "note": "It never writes to stdout; the notice is one stderr line. A caller that \
                     needs a truly read-only invocation sets one of the three variables.",
        },
        "commands": {
            "ask": {
                "stdout": "the reply text, or one JSON envelope with --json/--output-schema; \
                           a delegation packet in a non-ask --mode with --json",
                "stderr": "progress, the heartbeat while a reply generates, the wait line when \
                           another run holds the window",
                "writes": ["ledger", "receipt when --request-id is set"],
            },
            "run": {
                "stdout": "the model's final answer",
                "stderr": "progress; tool output goes into the conversation, not the terminal",
                "writes": ["whatever the tools write under --cwd"],
            },
            "review": {
                "stdout": "the review",
                "stderr": "progress; the kept worktree path with --keep",
                "writes": ["ledger", "a throwaway git worktree, removed unless --keep"],
            },
            "serve": {
                "stdout": "nothing — it is an HTTP server",
                "stderr": "startup lines and per-request errors",
                "writes": ["ledger entries for the channel's page-load and send events"],
            },
            "mcp": {
                "stdout": "nothing — it is an HTTP server",
                "stderr": "startup lines and per-request errors",
                "writes": ["whatever the exposed tools write under --cwd"],
            },
            "agent-mcp": {
                "stdout": "newline-delimited JSON-RPC, one response per line",
                "stderr": "diagnostics only",
                "writes": ["ledger", "receipt per request", "cancel marker while a request runs"],
            },
            "handoff": {
                "stdout": "the assembled command (dry-run) or the executor's output",
                "stderr": "progress",
                "writes": ["ledger — always, dry-run included"],
            },
            "init": {
                "stdout": "the token and the next steps",
                "stderr": "progress",
                "writes": ["auth (mode 0600 on unix)"],
            },
            "work": {
                "stdout": "the model's report",
                "stderr": "progress and turn markers",
                "writes": ["ledger"],
            },
            "refresh": {
                "stdout": "nothing",
                "stderr": "progress",
                "writes": ["ledger"],
            },
            "status": {
                "stdout": "one JSON object with the receipt's fields",
                "stderr": "`error: …` when there is no readable receipt",
                "writes": [],
                "note": "status writes no request state: it answers while another run holds the \
                         window. The one thing it may still touch is the process-wide \
                         update-check cache (see `update_check`), which every command may touch \
                         before dispatch, and which three environment variables turn off.",
            },
            "resume": {
                "stdout": "one JSON envelope",
                "stderr": "progress",
                "writes": ["ledger", "receipt update"],
            },
            "cancel": {
                "stdout": "one JSON envelope, always with request_id",
                "stderr": "progress",
                "writes": ["ledger", "receipt update", "cancel marker for an agent-mcp owner"],
            },
            "upgrade": {
                "stdout": "the version line, or JSON with --json",
                "stderr": "progress and the install route it chose",
                "writes": ["the installed binary", "the refreshed skill copies"],
            },
        },
        "note": "`writes` lists the command-specific state a run may create, not every file the \
                 process touches: a command that fails before reaching the write creates \
                 nothing, and `process_wide` applies on top of every command. An empty list \
                 means the command creates no state of its own — it does not mean the process \
                 writes nothing, because the update check may still run before dispatch.",
    })
}

fn environment() -> Value {
    json!({
        "read": [
            {"name": "HOME", "meaning": "the home directory the state dir and the lock live in"},
            {"name": "USERPROFILE", "meaning": "the home directory on Windows"},
            {"name": "HOMEDRIVE", "meaning": "the Windows home drive"},
            {"name": "HOMEPATH", "meaning": "the Windows home path"},
            {"name": "XDG_CACHE_HOME", "meaning": "where the update-check cache is kept"},
            {"name": "PATH", "meaning": "where the chrome-use binary is looked for"},
            {
                "name": "LOCALAPPDATA",
                "meaning": "a Windows install spot searched for chrome-use when it is not on PATH",
            },
        ],
        "read_for_update_check": [
            {"name": "CI", "meaning": "suppresses the daily new-version line"},
            {"name": "CHATGPT_USE_NO_UPDATE_CHECK", "meaning": "suppresses the daily new-version line"},
            {"name": "USE_NO_UPDATE_CHECK", "meaning": "suppresses the daily new-version line"},
            {
                "name": "GITHUB_TOKEN",
                "meaning": "sent to api.github.com as a Bearer header, and only there, to lift \
                            its rate limit on the release lookup",
            },
        ],
        "read_for_pacing": [
            {
                "name": "CHATGPT_USE_IGNORE_COOLDOWN",
                "meaning": "any non-empty value other than 0 skips the account cooldown check",
            },
            {
                "name": "CHATGPT_USE_WARN_LOADS_PER_HOUR",
                "meaning": "page-load count per hour that triggers the pace warning; 0 disables it",
                "default": "15",
            },
            {
                "name": "CHATGPT_USE_WARN_SENDS_PER_HOUR",
                "meaning": "prompt count per hour that triggers the pace warning; 0 disables it",
                "default": "40",
            },
        ],
        "read_for_serve": [
            {
                "name": "CHATGPT_USE_SERVE_TOKEN",
                "meaning": "the shared secret `serve` asks callers for; an explicit --token \
                            wins over it",
            },
        ],
        "install_script": [
            {"name": "CHATGPT_USE_INSTALL_DIR", "meaning": "where install.sh puts the binary; defaults to ~/.local/bin"},
            {"name": "CHATGPT_USE_VERSION", "meaning": "the release tag install.sh installs; without it the tag is resolved from the API"},
            {"name": "CGU_BIN_DIR", "meaning": "the directory install.ps1 installs into"},
        ],
        "test_only": [
            {"name": "CGU_TEST_LOCK_DIR", "meaning": "points the lock tests at a temp directory"},
        ],
        "note": "Nothing else is read from the environment. The `serve` token is the one secret \
                 a caller may put in the environment instead of in argv, where every process on \
                 the machine can read it. The `bash` tool rebuilds the child's environment \
                 without secret-looking names.",
    })
}

// ---------------------------------------------------------------------------
// The tests that keep the contract honest
// ---------------------------------------------------------------------------

#[cfg(test)]
mod tests {
    use super::*;

    /// The checked-in contract, parsed.
    fn checked_in() -> Value {
        let path =
            std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("docs/contract/contract.json");
        let text = std::fs::read_to_string(&path)
            .unwrap_or_else(|e| panic!("cannot read {}: {e}", path.display()));
        serde_json::from_str(&text).expect("docs/contract/contract.json is valid JSON")
    }

    /// The contract file must match the code, byte for byte after parsing.
    ///
    /// When it does not, the surface changed and the contract has to change
    /// with it: run `cargo test contract::tests::update_the_contract_files -- --ignored`.
    #[test]
    fn the_checked_in_contract_matches_the_code() {
        let want = checked_in();
        let got = snapshot();
        if want != got {
            let want_keys: Vec<&String> = want.as_object().unwrap().keys().collect();
            let got_keys: Vec<&String> = got.as_object().unwrap().keys().collect();
            assert_eq!(want_keys, got_keys, "the contract's sections changed");
            for key in want_keys {
                if want[key] != got[key] {
                    panic!(
                        "the contract section {key:?} no longer matches the code.\n\
                         expected: {}\nfound:    {}\n\
                         update it with: cargo test contract::tests::update_the_contract_files -- --ignored",
                        serde_json::to_string_pretty(&want[key]).unwrap(),
                        serde_json::to_string_pretty(&got[key]).unwrap(),
                    );
                }
            }
        }
    }

    /// The rendered help must match the checked-in snapshot.
    #[test]
    fn the_checked_in_help_matches_the_code() {
        let path = std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("docs/contract/help.txt");
        let want = std::fs::read_to_string(&path)
            .unwrap_or_else(|e| panic!("cannot read {}: {e}", path.display()));
        assert_eq!(
            want,
            help_text(),
            "the help output changed; update it with: \
             cargo test contract::tests::update_the_contract_files -- --ignored"
        );
    }

    /// Rewrite the checked-in contract files. Run it when the surface changed:
    ///
    /// ```text
    /// cargo test contract::tests::update_the_contract_files -- --ignored
    /// ```
    #[test]
    #[ignore = "rewrites docs/contract/{contract.json,help.txt}"]
    fn update_the_contract_files() {
        let dir = std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("docs/contract");
        std::fs::create_dir_all(&dir).unwrap();
        std::fs::write(
            dir.join("contract.json"),
            format!("{}\n", serde_json::to_string_pretty(&snapshot()).unwrap()),
        )
        .unwrap();
        std::fs::write(dir.join("help.txt"), help_text()).unwrap();
        eprintln!("wrote {}/contract.json and help.txt", dir.display());
    }

    /// Every status the error kinds map to must have an exit code.
    #[test]
    fn every_error_status_has_an_exit_code() {
        for kind in crate::channel::ALL_KINDS {
            let status = kind.status();
            let code = crate::structured::exit_code(status);
            assert!(
                code > 0,
                "status {status:?} (kind {:?}) has no exit code of its own",
                kind.as_str()
            );
        }
    }

    /// Every environment variable the shipped code reads must be in the
    /// contract.
    ///
    /// A variable the contract omits is a contract a Python port can break
    /// without any test noticing, which is exactly how `LOCALAPPDATA`,
    /// `GITHUB_TOKEN`, the pacing variables and the install-script variables
    /// went unlisted.
    ///
    /// Scope is the REACHABLE binary, not every `src/*.rs`: test-only helpers
    /// read `CGU_TEST_LOCK_DIR` and use `env::set_var`, and config files under
    /// `src/contract/` are not part of the shipped surface either.
    ///
    /// What this is and is not: it is a lexical scan, not a Rust parser, and it
    /// exists because centralizing every read behind one declaration would mean
    /// changing the production code that issue #13 must not touch. It resolves
    /// literal helper calls, `const` arrays (one line or several), and reports
    /// an aliased accessor or an unresolvable argument through the fail-closed
    /// allowlist below. It can still miss an access pattern nobody has written
    /// yet; when that happens the allowlist forces a decision rather than a
    /// silent pass, which is the property this test is here to provide.
    #[test]
    fn the_contract_lists_every_environment_variable_the_code_reads() {
        let mut listed: Vec<String> = Vec::new();
        for (group, vars) in environment().as_object().unwrap() {
            // `note` is prose; every other key is a group of {name, ...}.
            if group == "note" {
                continue;
            }
            for var in vars.as_array().into_iter().flatten() {
                listed.push(var["name"].as_str().unwrap().to_string());
            }
        }

        let mut used: Vec<String> = Vec::new();
        let mut opaque: Vec<String> = Vec::new();
        let mut stack = vec![std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("src")];
        while let Some(dir) = stack.pop() {
            for entry in std::fs::read_dir(&dir).unwrap().flatten() {
                let path = entry.path();
                if path.is_dir() {
                    // `contract/` holds this file's own data, not shipped reads.
                    if path.file_name().is_some_and(|n| n == "contract") {
                        continue;
                    }
                    stack.push(path);
                } else if path.extension().is_some_and(|e| e == "rs") {
                    let source = read_shipped_source(&path);
                    used.extend(env_names_in(&source));
                    opaque.extend(opaque_env_reads_in(&source, &path));
                }
            }
        }
        used.sort();
        used.dedup();

        for name in used {
            assert!(
                listed.contains(&name),
                "{name} is read by the code but missing from the contract's environment section; \
                 add it there so the port knows to read it too"
            );
        }

        // Fail closed. A read this scan cannot resolve to a name would slip
        // past the check above, which is exactly the miss the test exists to
        // prevent. Each known indirect read is allowed by file AND by count, so
        // a second one of the same shape in the same file still fails.
        let mut stray: Vec<String> = Vec::new();
        let mut seen: std::collections::BTreeMap<(String, String), usize> =
            std::collections::BTreeMap::new();
        for read in opaque {
            let allowed = ALLOWED_OPAQUE_READS
                .iter()
                .find(|(file, what, _)| read.contains(file) && read.contains(what));
            match allowed {
                Some((file, what, limit)) => {
                    let n = seen
                        .entry((file.to_string(), what.to_string()))
                        .or_insert(0);
                    *n += 1;
                    if *n > *limit {
                        stray.push(read);
                    }
                }
                None => stray.push(read),
            }
        }
        stray.sort();
        stray.dedup();
        assert!(
            stray.is_empty(),
            "these environment reads are not literal and are not in the reviewed allowlist \
             (or exceed its count), so the contract cannot be checked against them:\n  {}\n\
             Give them a literal name, or add them to ALLOWED_OPAQUE_READS with a reason.",
            stray.join("\n  ")
        );
    }

    /// Indirect environment reads that are known and harmless to the contract,
    /// each with the reason it cannot hide a variable the port must read.
    ///
    /// The literal scanners above still resolve the names at the call sites;
    /// these entries only stop the fail-closed check from re-reporting plumbing.
    ///
    /// Each entry names the **construct**, not just the file: the same
    /// `var(name)` in a file is allowed only as many times as listed here, so a
    /// second, different indirect read in the same file still fails.
    const ALLOWED_OPAQUE_READS: &[(&str, &str, usize)] = &[
        // `real_env(k)` is the accessor `update::disabled` is handed. Its names
        // are the NO_CHECK_VARS array (scanned) and XDG_CACHE_HOME (literal).
        ("src/update.rs", "var(k", 1),
        ("src/update.rs", "env(k", 2),
        // The two pacing helpers, whose call sites pass literals, plus the
        // `var(name)` inside their bodies.
        ("src/throttle.rs", "env_flag(name", 1),
        ("src/throttle.rs", "env_u64(name", 1),
        ("src/throttle.rs", "var(name", 2),
        // The secret-env filter walks every variable to drop the secret-looking
        // ones from a child's environment. It reads no value the contract names.
        ("src/tools.rs", "env::vars()", 1),
    ];

    /// Environment reads that do not name the variable literally.
    ///
    /// `std::env::vars()` and `env::var(x)` with an expression cannot be
    /// compared to a name, so they are returned for the caller to judge instead
    /// of being guessed at.
    pub(super) fn opaque_env_reads_in(source: &str, path: &std::path::Path) -> Vec<String> {
        const OPAQUE: [&str; 4] = [
            "env::vars()",
            "env::vars_os()",
            "var(concat!",
            "var_os(concat!",
        ];
        let mut found = Vec::new();
        for pattern in OPAQUE {
            if source.contains(pattern) {
                found.push(format!("{}: {pattern}", path.display()));
            }
        }
        // An aliased accessor: `let read_env = std::env::var;` bypasses every
        // call-site pattern below, so the alias itself is the finding.
        // An aliased accessor: either an assignment (`let read_env =
        // std::env::var;`), a simple import (`use std::env::var as read_env;`),
        // or a grouped import (`use std::env::{var as read_env};`). All three
        // bypass every call-site pattern below, so the alias is the finding.
        for alias in [
            "= std::env::var;",
            "= std::env::var_os;",
            "= env::var;",
            "= env::var_os;",
            "use std::env::var as ",
            "use std::env::var_os as ",
            "use std::env::vars as ",
            "use std::env::vars_os as ",
        ] {
            if source.contains(alias) {
                found.push(format!("{}: {alias}", path.display()));
            }
        }
        // A grouped import that renames an accessor cannot be found by a fixed
        // string, so the braces are inspected: `use std::env::{var as f}` and
        // `use std::env::{var_os as g, var}` both hide a call site. Any `as`
        // inside a `{...}` that follows `std::env::` is reported, because the
        // call site then uses a name the helper scan does not know.
        for (at, _) in source.match_indices("std::env::{") {
            let body = &source[at + "std::env::{".len()..];
            let Some(closing) = body.find('}') else {
                continue;
            };
            let group = &body[..closing];
            if group.contains(" as ") {
                found.push(format!("{}: use std::env::{{{group}}}", path.display()));
            }
        }
        for (at, _) in source.match_indices("use std::{env::") {
            // `use std::{env::{var as f}}` — the env module nested a level deeper.
            let to_end = &source[at..];
            let Some(closing) = to_end.find('}') else {
                continue;
            };
            let group = &to_end[..closing];
            if group.contains(" as ") {
                found.push(format!("{}: {group}", path.display()));
            }
        }
        // A helper handed something that is not a string literal. Offsets
        // advance by whole characters so the slices stay on a char boundary.
        for helper in ["var(", "var_os(", "env(", "env_flag(", "env_u64("] {
            let bare = helper.trim_end_matches('(');
            let mut from = 0;
            while let Some(rel) = source[from..].find(helper) {
                let start = from + rel;
                let arg = start + helper.len();
                from = arg;
                // The helper name must start a word: `is_secret_env(name` is a
                // definition, not a read.
                let starts_word = source[..start]
                    .chars()
                    .next_back()
                    .is_none_or(|c| !(c.is_ascii_alphanumeric() || c == '_'));
                if !starts_word {
                    continue;
                }
                let before = source[..start].trim_end();
                // The definition of the helper itself: `fn env_flag(name: …)`.
                if before.ends_with("fn") || before.ends_with(&format!("fn {bare}")) {
                    continue;
                }
                // `Command::env(k, v)` SETS a child's variable; it reads none
                // of ours.
                if before.ends_with("cmd.") || before.ends_with(".cmd.") {
                    continue;
                }
                // A comment mentioning the call.
                let line_start = source[..start].rfind('\n').map_or(0, |i| i + 1);
                if source[line_start..start].trim_start().starts_with("//") {
                    continue;
                }
                let after = &source[arg..];
                if after.starts_with('"') || after.starts_with("concat!") {
                    continue;
                }
                let ident: String = after
                    .chars()
                    .take_while(|c| c.is_ascii_alphanumeric() || *c == '_' || *c == '.')
                    .collect();
                if ident.is_empty() {
                    continue;
                }
                found.push(format!("{}: {helper}{ident}…", path.display()));
            }
        }
        found
    }

    /// A source file with its `#[cfg(test)]` tail cut off.
    ///
    /// Test modules read their own fixtures; they are not the public surface.
    /// The cut looks for a `#[cfg(test)]` line that opens a module, which is
    /// how every test module in this tree is written.
    pub(super) fn read_shipped_source(path: &std::path::Path) -> String {
        let text = std::fs::read_to_string(path).unwrap_or_default();
        match text.find("\n#[cfg(test)]\nmod ") {
            Some(at) => {
                // Everything after the test module is NOT automatically
                // test-only: a top-level item may follow it. Keeping only the
                // head would silently stop scanning that item, so the tail is
                // scanned separately and only its `#[cfg(test)]`-gated parts
                // are expected to hold test reads.
                let mut kept = text[..at].to_string();
                kept.push('\n');
                kept.push_str(&shipped_after_test_modules(&text[at..]));
                kept
            }
            None => text,
        }
    }

    /// The production code that follows a `#[cfg(test)] mod tests` block.
    ///
    /// A test module is a block, not the rest of the file. This returns
    /// everything after its closing brace, minus any further test modules, so
    /// a top-level function written below a test module is still scanned.
    fn shipped_after_test_modules(tail: &str) -> String {
        let mut kept = String::new();
        let mut depth = 0usize;
        let mut started = false;
        for line in tail.lines() {
            // The module opens on the `#[cfg(test)]` / `mod` pair; count braces
            // until it closes, then keep what follows.
            if !started {
                started = line.contains("mod ") || line.contains('{');
                depth += line.matches('{').count();
                depth = depth.saturating_sub(line.matches('}').count());
                continue;
            }
            if depth > 0 {
                depth += line.matches('{').count();
                depth = depth.saturating_sub(line.matches('}').count());
                continue;
            }
            kept.push_str(line);
            kept.push('\n');
        }
        kept
    }

    /// The environment names a source file reads.
    ///
    /// Two shapes: a helper called with a literal (`env::var("X")`,
    /// `env::var_os("X")`, `env("X")`, `env_flag("X")`, `env_u64("X")`), and a
    /// list of names in a `const` array that is later iterated. The second is
    /// how `update.rs` turns off the daily notice, and looking only for the
    /// first made this test pass for a reason that had nothing to do with the
    /// check.
    ///
    /// A name is accepted only in environment shape (upper case, digits,
    /// `_`), so a helper that is handed something else does not invent a
    /// variable.
    pub(super) fn env_names_in(source: &str) -> Vec<String> {
        const HELPERS: [&str; 5] = ["var", "var_os", "env", "env_flag", "env_u64"];
        let mut names = Vec::new();
        for helper in HELPERS {
            let mut rest = source;
            while let Some(at) = rest.find(helper) {
                let after = &rest[at + helper.len()..];
                rest = after;
                // Only `helper("X")` — a bare word match inside another name
                // would invent variables.
                let Some(call) = after.strip_prefix("(\"") else {
                    continue;
                };
                match call.find('"') {
                    Some(end) if is_env_name(&call[..end]) => names.push(call[..end].to_string()),
                    _ => {}
                }
            }
        }
        // `const NAME: [&str; N] = ["A", "B"]` — every quoted element is a
        // candidate; the environment-shape filter keeps prompt or format lists
        // out. The array is read from `= [` to its closing `];`, so an array
        // spread over several lines is scanned just like a one-line one.
        let mut rest = source;
        while let Some(at) = rest.find("const ") {
            let after = &rest[at..];
            rest = &after["const ".len()..];
            if !after.contains(": [&str;") {
                continue;
            }
            let Some((_, tail)) = after.split_once("= [") else {
                continue;
            };
            let body = tail.split_once("];").map_or(tail, |(b, _)| b);
            for piece in body.split('"').skip(1).step_by(2) {
                if is_env_list_entry(piece) {
                    names.push(piece.to_string());
                }
            }
        }
        names
    }

    /// A name in environment-variable shape.
    /// An environment name as it appears in a direct read: `[A-Za-z0-9_]+`.
    ///
    /// Case is NOT part of it. `std::env::var("mysetting")` is a legal read and
    /// requiring upper case (or an underscore) would silently miss it, which is
    /// exactly what the review caught.
    fn is_env_name(name: &str) -> bool {
        !name.is_empty() && name.bytes().all(|b| b.is_ascii_alphanumeric() || b == b'_')
    }

    /// Whether an element of a `const [&str; N]` list is plausibly an
    /// environment name.
    ///
    /// A list has no call site to disambiguate it, so the shape has to. Real
    /// environment names in this tree are upper case or contain an underscore
    /// (`CI`, `my_setting`); a list of plain lower-case words is a content list
    /// (`png`, `jpg`), not an environment list. Direct reads use
    /// [`is_env_name`] and get the stricter, case-independent answer.
    fn is_env_list_entry(name: &str) -> bool {
        is_env_name(name) && name.bytes().any(|b| b == b'_' || b.is_ascii_uppercase())
    }

    /// The scanner must find the variables, not just pass by finding none.
    ///
    /// Both shapes matter: the direct call, and the `const` array that
    /// `update.rs` iterates to read the three opt-out variables. The array
    /// shape is the one a helper-only scan silently missed.
    #[test]
    fn the_environment_scanner_finds_known_variables() {
        let found = env_names_in(r#"let a = std::env::var("HOME"); let b = env_u64("X_Y", 1);"#);
        assert!(found.contains(&"HOME".to_string()), "{found:?}");
        assert!(found.contains(&"X_Y".to_string()), "{found:?}");

        let found = env_names_in(r#"const NO_CHECK_VARS: [&str; 2] = ["CI", "SKIP_IT"];"#);
        assert!(found.contains(&"CI".to_string()), "{found:?}");
        assert!(found.contains(&"SKIP_IT".to_string()), "{found:?}");

        // A lowercase first argument is not an environment variable, and a
        // list of non-environment strings is not read from the environment.
        assert!(!env_names_in(r#"env("not-a-var")"#)
            .iter()
            .any(|n| n == "not-a-var"));
        assert!(
            !env_names_in(r#"const KINDS: [&str; 2] = ["png", "jpg"];"#)
                .contains(&"png".to_string()),
            "a lowercase list is not an environment list"
        );
        // A direct read is not filtered by shape: a lower-case-only name is a
        // legal environment variable and must be found.
        assert!(
            env_names_in(r#"std::env::var("mysetting")"#).contains(&"mysetting".to_string()),
            "a lower-case-only name read directly must be reported"
        );
    }

    /// The shapes that used to slip through: a multi-line const array and an
    /// aliased accessor.
    ///
    /// Both were reported by the review, and both are the kind of thing a
    /// future change would plausibly write, so they are pinned here.
    #[test]
    fn the_environment_scanner_handles_arrays_across_lines_and_aliases() {
        let multiline = r#"
const NO_CHECK_VARS: [&str; 2] = [
    "CI",
    "SKIP_IT",
];
"#;
        let found = env_names_in(multiline);
        assert!(found.contains(&"CI".to_string()), "{found:?}");
        assert!(found.contains(&"SKIP_IT".to_string()), "{found:?}");

        let alias = r#"let read_env = std::env::var;"#;
        let opaque = opaque_env_reads_in(alias, std::path::Path::new("x.rs"));
        assert!(
            opaque.iter().any(|r| r.contains("std::env::var;")),
            "an aliased accessor must be reported, got {opaque:?}"
        );

        // An import alias is the other way to hide a read.
        let import = r#"use std::env::var as lookup_key;"#;
        let opaque = opaque_env_reads_in(import, std::path::Path::new("x.rs"));
        assert!(
            opaque.iter().any(|r| r.contains("as ")),
            "an imported accessor alias must be reported, got {opaque:?}"
        );

        // A grouped import renames the accessor just as effectively.
        let grouped = r#"use std::env::{var as lookup_key};"#;
        let opaque = opaque_env_reads_in(grouped, std::path::Path::new("x.rs"));
        assert!(
            opaque.iter().any(|r| r.contains("lookup_key")),
            "a grouped-import alias must be reported, got {opaque:?}"
        );
    }

    /// The runtime defaults that differ from clap must stay listed.
    ///
    /// `effective_default` is a hand-written match, so a flag can lose its
    /// entry when the match is edited and nothing would notice — a port would
    /// then read the clap default, which is not what runs.
    ///
    /// Two checks. Every flag whose clap default is a *different value* must
    /// carry an `effective_default` (that is the whole point of the field), and
    /// the specific defaults a caller would trip over are named one by one so
    /// losing one fails by name.
    #[test]
    fn the_runtime_defaults_that_differ_from_clap_are_still_declared() {
        let tree = cli_tree();
        let commands = tree["commands"].as_array().unwrap();
        let arg_of = |command: &str, arg: &str| -> Option<&Value> {
            commands
                .iter()
                .find(|c| c["name"].as_str() == Some(command))
                .and_then(|c| c["args"].as_array())
                .and_then(|args| args.iter().find(|a| a["id"].as_str() == Some(arg)))
        };

        // Named cases: the runtime value is not the clap value.
        for (command, arg) in [
            ("ask", "session"),
            ("work", "timeout"),
            ("work", "model"),
            ("mcp", "token"),
            ("mcp", "skills_dir"),
            ("refresh", "url"),
            ("run", "cwd"),
        ] {
            let declared =
                arg_of(command, arg).unwrap_or_else(|| panic!("{command} has no `{arg}`"));
            let eff = &declared["effective_default"];
            assert!(
                !eff.is_null(),
                "{command} --{arg} lost its effective_default; a port would read the clap \
                 default, which is not what runs"
            );
        }

        // `work --timeout` is the one flag whose two defaults are both set and
        // disagree; if that stops being true, the docs claiming it are wrong.
        let timeout = &arg_of("work", "timeout").unwrap()["effective_default"]["value"];
        assert_eq!(
            timeout.as_str(),
            Some("1200"),
            "work --timeout must still resolve above the clap default of 300"
        );
    }

    /// The defaults quoted in the prose must match the JSON.
    ///
    /// `BASELINE.md` is honest that prose is not compared as a whole, and the
    /// review pointed out the cost: a changed default regenerates the JSON,
    /// the suite passes, and `CLI.md` keeps the old number. These are the
    /// defaults a caller most often copies, so they are checked by value.
    #[test]
    fn the_defaults_the_prose_quotes_match_the_contract() {
        let cli = std::fs::read_to_string(
            std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("docs/contract/CLI.md"),
        )
        .unwrap();
        let tree = cli_tree();
        let commands = tree["commands"].as_array().unwrap();
        let value = |command: &str, arg: &str| -> String {
            let declared = commands
                .iter()
                .find(|c| c["name"].as_str() == Some(command))
                .and_then(|c| c["args"].as_array())
                .and_then(|args| args.iter().find(|a| a["id"].as_str() == Some(arg)))
                .unwrap_or_else(|| panic!("{command} has no `{arg}`"));
            let eff = &declared["effective_default"]["value"];
            match (eff.as_str(), declared["default"].as_str()) {
                (Some(s), _) => s.to_string(),
                (None, Some(s)) => s.to_string(),
                (None, None) => String::new(),
            }
        };
        for (command, arg, must_appear) in [
            ("run", "max_steps", "40"),
            ("review", "max_steps", "20"),
            ("serve", "port", "8787"),
            ("mcp", "port", "8788"),
            ("mcp", "bash_timeout", "300"),
            ("work", "max_turns", "8"),
        ] {
            let got = value(command, arg);
            assert_eq!(
                got, must_appear,
                "{command} --{arg} is {got} in the contract"
            );
            assert!(
                cli.contains(must_appear),
                "CLI.md no longer quotes {must_appear}, which {command} --{arg} still defaults to"
            );
        }
        // The three defaults that are not the clap value, quoted in the prose.
        assert_eq!(value("work", "timeout"), "1200");
        assert_eq!(value("work", "model"), "instant");
        assert!(
            cli.contains("1200"),
            "CLI.md must quote work's 1200 s floor"
        );
    }

    /// The prose must not fall behind the contract.
    ///
    /// `CLI.md` is informative, but a command that exists in `contract.json`
    /// and is missing from it is a reviewer being told the surface is smaller
    /// than it is. This does not check the prose *content* — only coverage.
    #[test]
    fn the_prose_documents_every_command_the_contract_names() {
        let dir = std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("docs/contract");
        let cli = std::fs::read_to_string(dir.join("CLI.md")).unwrap();
        for command in cli_tree()["commands"].as_array().unwrap() {
            let name = command["name"].as_str().unwrap();
            assert!(
                cli.contains(&format!("`{name}`")),
                "CLI.md does not document `{name}`, which the contract names"
            );
        }
    }

    /// The contract's `output` section must cover every command, and must keep
    /// the one promise a caller can rely on without reading output: `status`
    /// writes nothing.
    ///
    /// The section is hand-maintained, so this test is what stops a new command
    /// (or a new side effect) from existing only in the prose.
    #[test]
    fn every_command_declares_where_it_writes_and_what_it_prints() {
        let output = output();
        let commands = output["commands"].as_object().unwrap();
        for command in cli_tree()["commands"].as_array().unwrap() {
            let name = command["name"].as_str().unwrap();
            let entry = commands
                .get(name)
                .unwrap_or_else(|| panic!("{name} has no entry in the contract's output section"));
            // Every entry answers both questions, even when the answer is "nothing".
            assert!(
                entry["stdout"].as_str().is_some(),
                "{name} must say what it prints on stdout"
            );
            assert!(
                entry["stderr"].as_str().is_some(),
                "{name} must say what it prints on stderr"
            );
            assert!(
                entry["writes"].as_array().is_some(),
                "{name} must say what it writes, `[]` if nothing"
            );
        }
        // No entry without a command: a renamed command would otherwise leave a
        // stale line behind and the coverage above would not notice.
        for name in commands.keys() {
            assert!(
                cli_tree()["commands"]
                    .as_array()
                    .unwrap()
                    .iter()
                    .any(|c| c["name"].as_str() == Some(name.as_str())),
                "the output section names {name}, which is not a command"
            );
        }
        // `status` writes no request state. It is not literally side-effect
        // free: the process-wide update check may write its cache first, which
        // the output section says in `process_wide` rather than hiding here.
        assert_eq!(
            commands["status"]["writes"].as_array().unwrap().len(),
            0,
            "status must not write request state"
        );
        assert!(
            output["process_wide"]["update_check"].as_str().is_some(),
            "the process-wide update check must be declared, or `writes: []` overpromises"
        );
    }

    /// The contract must name every kind of error the code can produce.
    #[test]
    fn the_contract_lists_every_error_kind() {
        let kinds = &error_kinds()["kinds"];
        let listed: Vec<&str> = kinds
            .as_array()
            .unwrap()
            .iter()
            .map(|k| k["kind"].as_str().unwrap())
            .collect();
        for kind in crate::channel::ALL_KINDS {
            assert!(
                listed.contains(&kind.as_str()),
                "{} is missing",
                kind.as_str()
            );
        }
        assert_eq!(listed.len(), crate::channel::ALL_KINDS.len());
    }
}
