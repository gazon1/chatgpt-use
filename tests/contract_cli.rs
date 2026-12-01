//! The CLI contract, end to end through the real binary.
//!
//! These are the checks a caller can make without a browser: the version, the
//! help, the usage-error exit code, and a command that never touches the
//! browser. They compare the binary against `docs/contract/contract.json`, so
//! a change to the public surface has to change the contract too.
//!
//! Nothing here opens chatgpt.com: `CI=1` also keeps the daily new-version
//! notice out of stderr, so the stderr assertions are about the command.

use std::process::{Command, Output};
use std::sync::atomic::{AtomicUsize, Ordering};

/// The contract file, parsed.
fn contract() -> serde_json::Value {
    let path = std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("docs/contract/contract.json");
    let text = std::fs::read_to_string(&path)
        .unwrap_or_else(|e| panic!("cannot read {}: {e}", path.display()));
    serde_json::from_str(&text).expect("docs/contract/contract.json is valid JSON")
}

/// Run the binary in a temp home, offline.
///
/// The tests run in parallel, so every call needs its own home: a shared one
/// would be deleted out from under a sibling test.
fn run(args: &[&str]) -> Output {
    static NEXT: AtomicUsize = AtomicUsize::new(0);
    let home = std::env::temp_dir().join(format!(
        "chatgpt-use-contract-{}-{}",
        std::process::id(),
        NEXT.fetch_add(1, Ordering::Relaxed)
    ));
    let _ = std::fs::remove_dir_all(&home);
    std::fs::create_dir_all(home.join("cache")).unwrap();
    let out = Command::new(env!("CARGO_BIN_EXE_chatgpt-use"))
        .args(args)
        .env("HOME", &home)
        .env("USERPROFILE", &home)
        .env("XDG_CACHE_HOME", home.join("cache"))
        .env("CI", "1")
        .output()
        .unwrap();
    let _ = std::fs::remove_dir_all(&home);
    out
}

fn stdout(out: &Output) -> String {
    String::from_utf8_lossy(&out.stdout).to_string()
}

fn stderr(out: &Output) -> String {
    String::from_utf8_lossy(&out.stderr).to_string()
}

#[test]
fn the_version_is_the_one_the_contract_names() {
    let out = run(&["--version"]);
    assert_eq!(out.status.code(), Some(0), "{}", stderr(&out));
    let want = format!(
        "chatgpt-use {}",
        contract()["package"]["version"].as_str().unwrap()
    );
    assert_eq!(stdout(&out).trim(), want);
    // The Python package is the version authority; the Cargo version is not.
    assert_eq!(want, format!("chatgpt-use {}", env!("CHATGPT_USE_VERSION")));
}

#[test]
fn the_help_lists_every_command_the_contract_names() {
    let out = run(&["--help"]);
    assert_eq!(out.status.code(), Some(0), "{}", stderr(&out));
    let help = stdout(&out);
    for command in contract()["cli"]["commands"].as_array().unwrap() {
        let name = command["name"].as_str().unwrap();
        assert!(
            help.contains(name),
            "`{name}` is missing from the help:\n{help}"
        );
    }
}

#[test]
fn every_subcommand_has_help_that_exits_zero() {
    for command in contract()["cli"]["commands"].as_array().unwrap() {
        let name = command["name"].as_str().unwrap();
        let out = run(&[name, "--help"]);
        assert_eq!(out.status.code(), Some(0), "{name}: {}", stderr(&out));
        let help = stdout(&out);
        for arg in command["args"].as_array().unwrap() {
            let Some(long) = arg["long"].as_str() else {
                continue;
            };
            assert!(
                help.contains(long),
                "`{name}` does not document `{long}`:\n{help}"
            );
        }
    }
}

#[test]
fn a_usage_error_exits_two() {
    // A missing required argument and an unknown flag are both usage errors.
    for args in [
        &["ask"][..],
        &["ask", "hi", "--nope"][..],
        &["no-such-command"][..],
    ] {
        let out = run(args);
        assert_eq!(out.status.code(), Some(2), "{args:?}: {}", stderr(&out));
        assert!(stdout(&out).is_empty(), "{args:?}: {}", stdout(&out));
        assert!(
            stderr(&out).to_lowercase().contains("usage"),
            "{args:?}: {}",
            stderr(&out)
        );
    }
}

#[test]
fn status_with_an_invalid_id_fails_on_stderr_and_exits_one() {
    let out = run(&["status", "not a valid id"]);
    assert_eq!(out.status.code(), Some(1), "{}", stderr(&out));
    assert!(stdout(&out).is_empty(), "{}", stdout(&out));
    let err = stderr(&out);
    assert!(err.starts_with("error: "), "{err}");
    assert!(err.contains("invalid request id"), "{err}");
}

#[test]
fn status_with_an_unknown_id_fails_the_same_way() {
    let out = run(&["status", "no-such-request"]);
    assert_eq!(out.status.code(), Some(1), "{}", stderr(&out));
    assert!(stdout(&out).is_empty(), "{}", stdout(&out));
    assert!(
        stderr(&out).contains("no receipt for request"),
        "{}",
        stderr(&out)
    );
}
