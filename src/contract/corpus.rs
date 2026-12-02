//! The failure-semantics corpus, executable.
//!
//! `docs/failure-semantics-corpus.md` states what must happen and what must
//! never happen. This module turns it into a machine-readable file
//! (`docs/contract/failure-corpus.json`) and into tests for the cases that can
//! be decided WITHOUT a browser.
//!
//! Nothing here talks to chatgpt.com. A case whose precondition is browser
//! state is listed with `"automated": false` and the reason it cannot be
//! decided offline — an unverified case is said to be unverified, not quietly
//! counted as a pass.

use serde_json::{json, Value};

/// Bumped when the SHAPE of the corpus file changes (not when a case does).
pub const CORPUS_VERSION: u32 = 2;

/// The markdown the corpus is derived from.
const SOURCE: &str = "docs/failure-semantics-corpus.md";

// ---------------------------------------------------------------------------
// What each case is, and whether it can be decided offline
// ---------------------------------------------------------------------------

/// One corpus case: the prose, plus how (or whether) it is checked.
struct Meta {
    id: &'static str,
    /// The Rust test that decides this case offline.
    test: Option<&'static str>,
    /// The test in the Python tree that decides this case, the way pytest
    /// addresses it (`tests/python/path/to/file.py::test_name`).
    python_test: Option<&'static str>,
    /// The issue that owns the case while no test decides it.
    owner: Option<&'static str>,
    /// Why the case cannot be decided offline.
    reason: Option<&'static str>,
}

impl Meta {
    /// A case both trees decide: the Rust reference today, the Python port
    /// too.
    const fn in_both(id: &'static str, test: &'static str, python_test: &'static str) -> Self {
        Meta {
            id,
            test: Some(test),
            python_test: Some(python_test),
            owner: None,
            reason: None,
        }
    }

    /// A case only the Python tree decides: the port is the implementation
    /// the corpus is about, and the Rust reference has no test for it.
    const fn in_python(id: &'static str, python_test: &'static str) -> Self {
        Meta {
            id,
            test: None,
            python_test: Some(python_test),
            owner: None,
            reason: None,
        }
    }

    /// A case nobody decides yet: an issue owns it, and the reason says why
    /// it cannot be decided offline right now.
    const fn owned(id: &'static str, owner: &'static str, reason: &'static str) -> Self {
        Meta {
            id,
            test: None,
            python_test: None,
            owner: Some(owner),
            reason: Some(reason),
        }
    }

    /// A case about a path the tool does not have: nobody owns it, because
    /// nobody is going to build it.
    const fn out_of_scope(id: &'static str, reason: &'static str) -> Self {
        Meta {
            id,
            test: None,
            python_test: None,
            owner: None,
            reason: Some(reason),
        }
    }
}

/// The hand-written half: which cases are executable, and which are not.
///
/// The case TEXT lives in the markdown; only this table is hand-maintained
/// here. A case that becomes decidable offline moves from `browser` to
/// `automated` — that is the whole point of the conversion.
///
/// A case may name a test in the Rust tree, a test in the Python tree, or
/// both. The Python tree is the port, so a case the port decides names the
/// pytest test that decides it.
///
/// The table also names the OWNER of a case nobody decides yet, so that every
/// case says who has to decide it. `tests/python/test_failure_corpus.py`
/// checks that a named owner is an issue the migration plan knows, and that a
/// named Python test really exists; `tests/python/test_corpus_coverage.py`
/// checks that every case the port owns is decided in the Python tree.
const META: &[Meta] = &[
    Meta::in_both(
        "1.1",
        "contract::corpus::tests::case_1_1_an_unpinned_turn_is_not_blocked",
        "tests/python/test_turn_state_machine.py::test_case_1_1_an_unpinned_turn_is_not_blocked",
    ),
    Meta::in_python(
        "1.2",
        "tests/python/test_turn_state_machine.py::test_case_1_2_a_drifted_tab_is_steered_back_before_the_send",
    ),
    Meta::in_both(
        "1.3",
        "contract::corpus::tests::case_1_3_a_drifted_conversation_fails_closed",
        "tests/python/test_turn_state_machine.py::test_case_1_3_a_drifted_conversation_fails_closed",
    ),
    Meta::in_python(
        "1.4",
        "tests/python/test_turn_state_machine.py::test_case_1_4_a_deleted_conversation_is_an_error_and_not_a_new_chat",
    ),
    Meta::in_python(
        "2.1",
        "tests/python/test_turn_state_machine.py::test_case_2_1_a_tab_closed_mid_generation_is_reattached",
    ),
    Meta::in_python(
        "2.2",
        "tests/python/test_turn_state_machine.py::test_case_2_2_a_lost_tab_without_an_id_says_there_is_nothing_to_reattach",
    ),
    Meta::in_both(
        "2.3",
        "contract::corpus::tests::case_2_3_one_miss_does_not_reattach",
        "tests/python/test_turn_state_machine.py::test_case_2_3_one_miss_does_not_reattach",
    ),
    Meta::in_both(
        "3.1",
        "contract::corpus::tests::case_3_1_an_ambiguous_submit_is_typed_and_never_resent",
        "tests/python/test_turn_state_machine.py::test_case_3_1_an_ambiguous_submit_is_typed_and_never_resent",
    ),
    Meta::in_python(
        "3.2",
        "tests/python/test_turn_state_machine.py::test_case_3_2_a_swallowed_enter_falls_back_to_the_send_button",
    ),
    Meta::in_python(
        "3.3",
        "tests/python/test_turn_state_machine.py::test_case_3_3_the_send_button_is_inert_once_the_prompt_is_on_the_server",
    ),
    Meta::in_python(
        "3.4",
        "tests/python/test_turn_state_machine.py::test_case_3_4_a_tab_that_dies_before_the_receipt_is_reattached",
    ),
    Meta::in_both(
        "4.1",
        "contract::corpus::tests::case_4_1_an_unfinished_turn_yields_no_reply",
        "tests/python/test_turn_state_machine.py::test_case_4_1_an_unfinished_turn_yields_no_reply",
    ),
    Meta::in_python(
        "4.2",
        "tests/python/test_turn_state_machine.py::test_case_4_2_a_slow_react_clear_is_not_a_failed_submit",
    ),
    Meta::in_python(
        "4.3",
        "tests/python/test_turn_state_machine.py::test_case_4_3_a_quiet_but_generating_reply_is_not_a_timeout",
    ),
    Meta::in_both(
        "5.1",
        "channel::lock_tests::explicit_home_preserves_shared_lock_location",
        "tests/python/test_surface_lock.py::test_two_sessions_serialize_globally",
    ),
    Meta::in_python(
        "5.2",
        "tests/python/test_turn_state_machine.py::test_case_5_2_a_browser_closed_before_the_first_turn_opens_a_fresh_chat",
    ),
    Meta::in_python(
        "5.3",
        "tests/python/test_turn_state_machine.py::test_case_5_3_a_browser_closed_after_the_submit_is_reattached",
    ),
    Meta::out_of_scope("6.1", "out of scope: no attachment path exists"),
    Meta::out_of_scope("6.2", "out of scope: no upload or download path exists"),
    Meta::out_of_scope("6.3", "out of scope: the transport is text in, text out"),
    // -- the browser/page recovery, decided by the Python tree (#32) ---------
    Meta::in_python(
        "7.1",
        "tests/python/test_turn_state_machine.py::test_case_7_1_the_load_limits_own_retry_is_pressed_once_and_the_chat_comes_back",
    ),
    Meta::in_python(
        "7.2",
        "tests/python/test_turn_state_machine.py::test_case_7_2_without_a_retry_the_page_reattaches_to_the_pinned_chat",
    ),
    Meta::in_python(
        "7.3",
        "tests/python/test_turn_state_machine.py::test_case_7_3_a_limit_that_survives_the_retry_navigates_once_back_to_the_pinned_chat",
    ),
    Meta::in_python(
        "7.4",
        "tests/python/test_turn_state_machine.py::test_case_7_4_the_account_throttle_is_not_a_chat_loading_limit",
    ),
    Meta::in_python(
        "7.5",
        "tests/python/test_turn_state_machine.py::test_case_7_5_a_finished_turn_behind_a_stale_tab_is_recovered_from_the_record",
    ),
    Meta::in_python(
        "7.6",
        "tests/python/test_turn_state_machine.py::test_case_7_6_an_open_turn_behind_a_quiet_dom_keeps_observing",
    ),
    Meta::in_python(
        "7.7",
        "tests/python/test_turn_state_machine.py::test_case_7_7_a_recovered_turn_never_resubmits_the_prompt",
    ),
    // -- the oversized prompt recovery, owned by #33 -------------------------
    // The Python tree decides these; the Rust reference has no such policy,
    // so `test` stays empty on purpose.
    Meta::in_python(
        "8.1",
        "tests/python/test_prompt_reduction.py::\
         test_case_8_1_a_confirmed_rejection_reduces_the_context_and_retries",
    ),
    Meta::in_python(
        "8.2",
        "tests/python/test_prompt_reduction.py::test_case_8_2_a_stale_rejection_reduces_nothing",
    ),
    Meta::in_python(
        "8.3",
        "tests/python/test_prompt_reduction.py::\
         test_case_8_3_a_max_tokens_reply_is_not_a_prompt_rejection",
    ),
    Meta::in_python(
        "8.4",
        "tests/python/test_prompt_reduction.py::\
         test_case_8_4_a_timeout_cancel_or_transport_failure_never_resends",
    ),
    Meta::in_python(
        "8.5",
        "tests/python/test_prompt_reduction.py::\
         test_case_8_5_required_content_alone_too_large_is_an_actionable_terminal_error",
    ),
    Meta::in_python(
        "8.6",
        "tests/python/test_prompt_reduction.py::\
         test_case_8_6_multibyte_text_and_required_content_survive_the_reduction",
    ),
];

// ---------------------------------------------------------------------------
// The markdown corpus
// ---------------------------------------------------------------------------

/// One row of a corpus table in the markdown.
struct Row {
    section: String,
    cells: Vec<String>,
}

/// Read the corpus tables out of the markdown.
///
/// The tables are the source of truth for the case text: the JSON is generated
/// from them, so the two can never disagree.
fn markdown_rows() -> Vec<Row> {
    let text = include_str!("../../docs/failure-semantics-corpus.md");
    let mut rows = Vec::new();
    let mut section = String::new();
    let mut table: Vec<Vec<String>> = Vec::new();

    for line in text.lines() {
        if let Some(rest) = line.strip_prefix("## ") {
            flush(&mut table, &section, &mut rows);
            section = rest.trim().to_string();
            continue;
        }
        let trimmed = line.trim();
        if trimmed.starts_with('|') && trimmed.ends_with('|') {
            table.push(split_row(trimmed));
        } else {
            flush(&mut table, &section, &mut rows);
        }
    }
    flush(&mut table, &section, &mut rows);
    rows
}

/// The cells of one `| a | b |` row, honouring `\|` as a literal pipe.
///
/// A corpus case may need a pipe in its prose. Splitting on every `|` would
/// turn it into an extra cell, so an escaped one is preserved and unescaped,
/// and the count check in `flush` still catches a genuinely malformed row.
fn split_row(line: &str) -> Vec<String> {
    // Strip exactly ONE unescaped delimiter at each end. `trim_matches('|')`
    // would also eat a literal `\|` that opens or closes a cell.
    let inner = line.strip_prefix('|').unwrap_or(line);
    let inner = match inner.strip_suffix('|') {
        // `...\|` is a literal pipe in the last cell, not the delimiter.
        Some(rest) if !rest.ends_with('\\') => rest,
        _ => inner,
    };
    let mut cells = Vec::new();
    let mut cell = String::new();
    let mut escaped = false;
    for ch in inner.chars() {
        if escaped {
            if ch != '|' {
                cell.push('\\');
            }
            cell.push(ch);
            escaped = false;
        } else if ch == '\\' {
            escaped = true;
        } else if ch == '|' {
            cells.push(cell.trim().to_string());
            cell.clear();
        } else {
            cell.push(ch);
        }
    }
    if escaped {
        cell.push('\\');
    }
    cells.push(cell.trim().to_string());
    cells
}

/// Turn one markdown table into rows: the header and the separator go.
fn flush(table: &mut Vec<Vec<String>>, section: &str, rows: &mut Vec<Row>) {
    let table = std::mem::take(table);
    let Some((header, body)) = table.split_first() else {
        return;
    };
    if !body
        .first()
        .is_some_and(|r| r.iter().all(|c| is_separator(c)))
    {
        // Not a table (or a table without a separator): leave it alone.
        return;
    }
    let columns = header.len();
    for (offset, cells) in body[1..].iter().enumerate() {
        if cells.iter().all(|c| is_separator(c)) {
            continue;
        }
        // A row with the wrong cell count is a broken table, not a blank line:
        // splitting on `|` means a literal pipe in a cell also lands here.
        // Skipping it would quietly drop a corpus case, so it fails loudly.
        assert_eq!(
            cells.len(),
            columns,
            "corpus table under {section:?} has a row with {} cells where the header has \
             {columns} (row {} after the separator): {:?}. Escape the pipe or fix the row.",
            cells.len(),
            offset + 2,
            cells.join(" | ")
        );
        rows.push(Row {
            section: section.to_string(),
            cells: cells.clone(),
        });
    }
}

fn is_separator(cell: &str) -> bool {
    !cell.is_empty() && cell.chars().all(|c| c == '-' || c == ':')
}

// ---------------------------------------------------------------------------
// The corpus
// ---------------------------------------------------------------------------

/// The whole corpus, as JSON: the markdown's cases plus the table above.
pub fn corpus() -> Value {
    let rows = markdown_rows();
    let mut cases = Vec::new();
    for row in &rows {
        let id = row.cells[0].clone();
        let meta = META
            .iter()
            .find(|m| m.id == id)
            .unwrap_or_else(|| panic!("the corpus case {id} has no entry in META"));
        cases.push(case_json(row, meta));
    }
    for meta in META {
        assert!(
            rows.iter().any(|r| r.cells[0] == meta.id),
            "META names the case {}, which the markdown does not have",
            meta.id
        );
    }

    json!({
        "corpus_version": CORPUS_VERSION,
        "source": SOURCE,
        "note": "The case text comes from the markdown; only the automation \
                 metadata is hand-written. `test` is the Rust test that decides \
                 the case, `python_test` the test in the Python tree that \
                 decides it, and `owner` the issue that owns the case until a \
                 test does. A case with `automated: false` is NOT verified — it \
                 needs a browser, or the code that decides it has not landed \
                 yet, and it is listed with the reason.",
        "cases": cases,
    })
}

/// One case, in the shape of the corpus file.
fn case_json(row: &Row, meta: &Meta) -> Value {
    let id = row.cells[0].clone();
    let out_of_scope = row.cells.len() == 3;
    let (case, precondition, action, required, forbidden) = if out_of_scope {
        (Some(row.cells[1].clone()), None, None, None, None)
    } else {
        (
            None,
            Some(row.cells[1].clone()),
            Some(row.cells[2].clone()),
            Some(row.cells[3].clone()),
            Some(row.cells[4].clone()),
        )
    };
    let implementation = row.cells[row.cells.len() - 1].clone();
    json!({
        "id": id,
        "section": row.section,
        "scope": if out_of_scope { "out_of_scope" } else { "in_scope" },
        "case": case,
        "precondition": precondition,
        "action": action,
        "required": required,
        "forbidden": forbidden,
        "implementation": implementation,
        "automated": meta.test.is_some() || meta.python_test.is_some(),
        "test": meta.test,
        "python_test": meta.python_test,
        "owner": meta.owner,
        "reason": meta.reason,
    })
}

// ---------------------------------------------------------------------------
// The tests that keep the corpus honest
// ---------------------------------------------------------------------------

#[cfg(test)]
mod tests {
    use super::*;

    /// The checked-in corpus, parsed.
    fn checked_in() -> Value {
        let path = std::path::Path::new(env!("CARGO_MANIFEST_DIR"))
            .join("docs/contract/failure-corpus.json");
        let text = std::fs::read_to_string(&path)
            .unwrap_or_else(|e| panic!("cannot read {}: {e}", path.display()));
        serde_json::from_str(&text).expect("docs/contract/failure-corpus.json is valid JSON")
    }

    /// The `fn` names that carry a `#[test]` attribute.
    ///
    /// A corpus case may point at any function by name; only a real `#[test]`
    /// can actually decide the case. The attribute sits directly above the `fn`
    /// in this tree, so a case naming a helper — or a function in a module
    /// without a test harness — is caught instead of counted as covered.
    fn declared_tests() -> Vec<String> {
        tests_with_files().into_iter().map(|(n, _)| n).collect()
    }

    /// Every `#[test]` fn, paired with the file that declares it.
    ///
    /// The file is what lets a corpus case's module path be checked: a path
    /// says `channel::lock_tests::…`, so the test must live in a file whose
    /// path ends that way, not merely share the function's name.
    fn tests_with_files() -> Vec<(String, std::path::PathBuf)> {
        let mut names = Vec::new();
        for file in source_function_files() {
            let text = std::fs::read_to_string(&file).unwrap_or_default();
            let lines: Vec<&str> = text.lines().collect();
            for (i, line) in lines.iter().enumerate() {
                let Some(rest) = line.trim().strip_prefix("fn ") else {
                    continue;
                };
                let name: String = rest
                    .chars()
                    .take_while(|c| c.is_ascii_alphanumeric() || *c == '_')
                    .collect();
                let mut j = i;
                let mut is_test = false;
                let mut ignored = false;
                // Walk back over the attributes directly above the `fn`.
                while j > 0 {
                    let above = lines[j - 1].trim();
                    if above.starts_with("#[") {
                        if above.starts_with("#[test]") || above.starts_with("#[tokio::test") {
                            is_test = true;
                        }
                        // An ignored test is not coverage: `cargo test` skips it.
                        if above.starts_with("#[ignore") {
                            ignored = true;
                        }
                        j -= 1;
                    } else if above.is_empty() {
                        break;
                    } else {
                        break;
                    }
                }
                if is_test && !ignored && !name.is_empty() {
                    names.push((name, file.clone()));
                }
            }
        }
        names
    }

    /// Every `.rs` under `src/`, plus the standalone files in `tests/`.
    fn source_function_files() -> Vec<std::path::PathBuf> {
        let root = std::path::Path::new(env!("CARGO_MANIFEST_DIR"));
        let mut files = Vec::new();
        let mut stack = vec![root.join("src")];
        while let Some(dir) = stack.pop() {
            let Ok(entries) = std::fs::read_dir(&dir) else {
                continue;
            };
            for entry in entries.flatten() {
                let path = entry.path();
                if path.is_dir() {
                    stack.push(path);
                } else if path.extension().is_some_and(|e| e == "rs") {
                    files.push(path);
                }
            }
        }
        if let Ok(entries) = std::fs::read_dir(root.join("tests")) {
            for entry in entries.flatten() {
                let path = entry.path();
                if path.extension().is_some_and(|e| e == "rs") {
                    files.push(path);
                }
            }
        }
        files
    }

    /// The checked-in corpus must match the markdown and the table above.
    #[test]
    fn the_checked_in_corpus_matches_the_markdown() {
        let want = checked_in();
        let got = corpus();
        assert_eq!(
            want, got,
            "the corpus changed; update it with: \
             cargo test contract::corpus::tests::update_the_corpus_file -- --ignored"
        );
    }

    /// Every automated case must name a test that exists.
    ///
    /// A case may name a Rust test, a test in the Python tree, or both. The
    /// Rust name is checked here — it has to be a real `#[test]`, in the
    /// module the path names. The Python name is checked by
    /// `tests/python/test_failure_corpus.py`, which is the side that can read
    /// the Python tree; here it is only checked for shape.
    #[test]
    fn every_automated_case_names_a_test_that_exists() {
        let tests = declared_tests();
        for case in corpus()["cases"].as_array().unwrap() {
            if !case["automated"].as_bool().unwrap() {
                continue;
            }
            // A case may be decided by the Rust tree, by the Python tree, or
            // by both. At least one of them has to exist.
            let rust_test = case["test"].as_str();
            let python_test = case["python_test"].as_str();
            assert!(
                rust_test.is_some() || python_test.is_some(),
                "case {} claims to be automated, but names no test at all",
                case["id"]
            );
            if let Some(test) = rust_test {
                let name = test.rsplit("::").next().unwrap();
                // A name that merely appears in the source is not a test: only a
                // `#[test]` actually decides the case.
                assert!(
                    tests.iter().any(|t| t == name),
                    "case {} names the test {test}, but no `#[test] fn {name}` exists — \
                     a case may only claim automated coverage by a real test",
                    case["id"]
                );
                // The name alone is not enough: the same name in another module
                // would satisfy it. Resolve the module path to a file and require
                // the named test to be declared there.
                if let Some((module, _)) = test.rsplit_once("::") {
                    let expected = module_path_to_file(module);
                    let all = tests_with_files();
                    let declared_in: Vec<&std::path::PathBuf> = all
                        .iter()
                        .filter(|(n, _)| n == name)
                        .map(|(_, f)| f)
                        .collect();
                    if let Some(expected) = expected {
                        assert!(
                            declared_in.iter().any(|f| f.ends_with(&expected)),
                            "case {} names {test}, but no `#[test] fn {name}` is declared in \
                             a file ending {expected:?}; found in {declared_in:?}",
                            case["id"]
                        );
                    }
                }
            }
            if let Some(test) = python_test {
                let (path, name) = test
                    .rsplit_once("::")
                    .expect("a python test is named `path/to/file.py::test_name`");
                let file = std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join(path);
                assert!(
                    file.exists(),
                    "case {} names the python test {test}, but {path} does not exist",
                    case["id"]
                );
                assert!(
                    python_test_names(&file).iter().any(|n| n == name),
                    "case {} names the python test {test}, but no `def {name}` is declared in \
                     {path}",
                    case["id"]
                );
            }
        }
    }

    /// The Python test functions a file declares.
    ///
    /// The Python side checks this with the `ast` module; this side reads the
    /// source, so the two gates cannot disagree about a file that does not
    /// parse.
    fn python_test_names(path: &std::path::Path) -> Vec<String> {
        let text = std::fs::read_to_string(path).unwrap_or_default();
        text.lines()
            .filter_map(|line| line.trim().strip_prefix("def "))
            .map(|rest| {
                rest.chars()
                    .take_while(|c| c.is_ascii_alphanumeric() || *c == '_')
                    .collect()
            })
            .collect()
    }

    /// A Python test name is the way pytest addresses a test.
    #[test]
    fn every_python_test_name_is_a_pytest_node_id() {
        for case in corpus()["cases"].as_array().unwrap() {
            let Some(python_test) = case["python_test"].as_str() else {
                continue;
            };
            let (file, name) = python_test
                .split_once("::")
                .unwrap_or_else(|| panic!("case {} names {python_test}, not a node id", case["id"]));
            assert!(
                file.starts_with("tests/python/") && file.ends_with(".py"),
                "case {} names {python_test}: the file is not a test module of the Python tree",
                case["id"]
            );
            assert!(
                file.rsplit('/').next().is_some_and(|f| f.starts_with("test_")),
                "case {} names {python_test}: the file is not a test module",
                case["id"]
            );
            assert!(
                name.starts_with("test_"),
                "case {} names {python_test}: {name} is not a test",
                case["id"]
            );
            let path = std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join(file);
            assert!(
                path.is_file(),
                "case {} names {python_test}, but {} does not exist",
                case["id"],
                path.display()
            );
        }
    }

    /// Every case says who decides it: a test, an owner, or the reason it is
    /// out of scope.
    ///
    /// A case nobody owns and no test decides is a case that fell through the
    /// cracks: it looks like a promise and nobody keeps it.
    #[test]
    fn every_case_is_decided_or_owned() {
        for case in corpus()["cases"].as_array().unwrap() {
            let decided = case["test"].is_string() || case["python_test"].is_string();
            let owned = case["owner"].is_string();
            let out_of_scope = case["scope"] == "out_of_scope";
            assert!(
                decided || owned || out_of_scope,
                "case {} is decided by no test and owned by no issue",
                case["id"]
            );
            if decided {
                assert!(
                    case["owner"].is_null(),
                    "case {} is decided by a test and needs no owner",
                    case["id"]
                );
            }
        }
    }

    /// Turn a module path into the file that should hold it.
    ///
    /// `channel::lock_tests` is `src/channel/lock_tests.rs`; `settings` (a test
    /// file) is `tests/settings.rs`. A path this cannot resolve returns `None`
    /// and is checked by name only, which is stated rather than pretended.
    fn module_path_to_file(module: &str) -> Option<std::path::PathBuf> {
        let root = std::path::Path::new(env!("CARGO_MANIFEST_DIR"));
        let mut current: Option<std::path::PathBuf> = None;
        for part in module.split("::") {
            if matches!(part, "crate" | "self" | "super") {
                continue;
            }
            // Follow the module tree instead of assuming every segment is a
            // directory: extending the current file path is right while the
            // next segment names a real file, and an INLINE module (`mod tests
            // { … }` inside a file) adds no path segment at all. This is what
            // makes `contract::corpus::tests` resolve to
            // `src/contract/corpus.rs` rather than `…/corpus/tests.rs`.
            let as_nested = match &current {
                Some(p) => p.with_file_name(part).with_extension("rs"),
                None => root.join("src").join(format!("{part}.rs")),
            };
            let as_child_of_dir = match &current {
                Some(p) => p.with_extension("").join(format!("{part}.rs")),
                None => root.join("src").join(format!("{part}.rs")),
            };
            current = if as_nested.exists() {
                Some(as_nested)
            } else if as_child_of_dir.exists() {
                Some(as_child_of_dir)
            } else {
                // No file for this segment: an inline module (or a module
                // declared with `#[path]`), so it contributes no path.
                current
            };
        }
        current.map(|p| p.strip_prefix(root).unwrap_or(&p).to_path_buf())
    }

    /// A module path resolves to the file that really holds it.
    ///
    /// Two shapes must both work: a file module (`channel::lock_tests` →
    /// `src/channel/lock_tests.rs`) and an INLINE module, which adds no path
    /// segment (`contract::corpus::tests` → `src/contract/corpus.rs`). Getting
    /// the second wrong is what two review rounds mistook for a failing suite.
    #[test]
    fn a_module_path_resolves_to_the_file_that_declares_it() {
        let got = module_path_to_file("contract::corpus::tests").expect("resolves");
        assert!(
            got.ends_with("src/contract/corpus.rs"),
            "inline module must resolve to its containing file, got {got:?}"
        );
        let got = module_path_to_file("channel::lock_tests").expect("resolves");
        assert!(
            got.ends_with("src/channel/lock_tests.rs"),
            "file module must resolve to its own file, got {got:?}"
        );
    }

    /// A `\|` in a cell is a literal pipe, not a column break.
    ///
    /// Without this a case that needs a pipe in its prose becomes an extra
    /// cell and the corpus panics on a row that is actually well-formed.
    #[test]
    fn a_row_honours_an_escaped_pipe() {
        let cells = split_row(r"| a | b \| c | d |");
        assert_eq!(cells, vec!["a", "b | c", "d"], "{cells:?}");
        // An unescaped pipe is still a column break.
        assert_eq!(split_row("| a | b |"), vec!["a", "b"]);
        // A literal pipe at a cell boundary is not a delimiter.
        assert_eq!(split_row(r"|\|lead | tail\| |"), vec!["|lead", "tail|"]);
    }

    /// Every case that is not automated must say why.
    #[test]
    fn every_unautomated_case_says_why() {
        for case in corpus()["cases"].as_array().unwrap() {
            if case["automated"].as_bool().unwrap() {
                assert!(
                    case["reason"].is_null(),
                    "case {} is automated and needs no reason",
                    case["id"]
                );
                continue;
            }
            assert!(
                case["reason"].as_str().is_some_and(|r| !r.is_empty()),
                "case {} is not automated and must say why",
                case["id"]
            );
        }
    }

    /// Rewrite the checked-in corpus. Run it when a case changed:
    ///
    /// ```text
    /// cargo test contract::corpus::tests::update_the_corpus_file -- --ignored
    /// ```
    #[test]
    #[ignore = "rewrites docs/contract/failure-corpus.json"]
    fn update_the_corpus_file() {
        let path = std::path::Path::new(env!("CARGO_MANIFEST_DIR"))
            .join("docs/contract/failure-corpus.json");
        std::fs::create_dir_all(path.parent().unwrap()).unwrap();
        std::fs::write(
            &path,
            format!("{}\n", serde_json::to_string_pretty(&corpus()).unwrap()),
        )
        .unwrap();
        eprintln!("wrote {}", path.display());
    }

    // -- the executable cases ------------------------------------------------

    /// 1.1 — a fresh chat has no conversation id yet, and that must not stop
    /// the first turn: ChatGPT only puts `/c/<id>` in the URL once the first
    /// turn is persisted.
    #[test]
    fn case_1_1_an_unpinned_turn_is_not_blocked() {
        assert!(crate::channel::convo_drift(None, None).is_none());
        assert!(crate::channel::convo_drift(None, Some("some-other-chat")).is_none());
    }

    /// 1.3 — the tab drifted off the pinned conversation: the turn must fail
    /// closed, naming both conversations, instead of answering from the wrong
    /// chat.
    #[test]
    fn case_1_3_a_drifted_conversation_fails_closed() {
        let msg = crate::channel::convo_drift(Some("A"), Some("B")).expect("must fail closed");
        assert!(msg.contains("A") && msg.contains("B"), "{msg}");
        // A blank new chat is a drift too, not a place to continue.
        let msg = crate::channel::convo_drift(Some("A"), None).expect("must fail closed");
        assert!(msg.contains("A"), "{msg}");
    }

    /// 2.3 — one failed poll is a hiccup; only a run of them means the tab is
    /// gone.
    #[test]
    fn case_2_3_one_miss_does_not_reattach() {
        assert_eq!(crate::channel::LOST_POLLS_BEFORE_REATTACH, 3);
        assert!(!crate::channel::reattach_after(1));
        assert!(!crate::channel::reattach_after(2));
        assert!(crate::channel::reattach_after(3));
    }

    /// 3.1 — an ambiguous submit is typed as such and is never retried.
    #[test]
    fn case_3_1_an_ambiguous_submit_is_typed_and_never_resent() {
        use crate::channel::{channel_error, ErrorKind, SubmitFailure, Submitted};

        let error =
            SubmitFailure::Ambiguous(anyhow::anyhow!("the page did not answer")).into_error();
        let typed = channel_error(&error).expect("an ambiguous submit is typed");
        assert_eq!(typed.kind, ErrorKind::SubmitUnknown);
        assert_eq!(typed.submitted, Submitted::Unknown);

        // A failure BEFORE the prompt was sent stays retryable.
        let error =
            SubmitFailure::BeforeSubmit(anyhow::anyhow!("the composer was gone")).into_error();
        assert!(channel_error(&error).is_none());

        // And the receipt keeps the id: an unknown submission never frees it.
        let mut receipt = crate::receipt::Receipt::accepted("example");
        receipt.state = "failed".into();
        receipt.submitted = "unknown".into();
        assert!(!crate::receipt::may_send(Some(&receipt)));
    }

    /// 4.1 — an unfinished turn yields no reply, so the previous turn's text is
    /// never scraped as this turn's answer.
    #[test]
    fn case_4_1_an_unfinished_turn_yields_no_reply() {
        use crate::channel::{judge_record, ServerTurn};

        let previous = ServerTurn {
            done: false,
            text: "the previous turn's text".into(),
            finish: None,
            reason: None,
        };
        assert_eq!(judge_record(previous).unwrap(), None);

        let finished = ServerTurn {
            done: true,
            text: "this turn's text".into(),
            finish: Some("stop".into()),
            reason: None,
        };
        assert_eq!(
            judge_record(finished).unwrap(),
            Some("this turn's text".into())
        );
    }
}
