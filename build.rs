//! The released version lives in the Python package (`src/chatgpt_use/__init__.py`),
//! which is the version authority after the distribution cutover (issue #7).
//!
//! The Rust tree is the reference implementation until issue #20 removes it, so
//! it has to report the same version as the Python CLI — reading it from the
//! Python source keeps one authority instead of two that can drift.

use std::path::Path;

fn main() {
    let init = Path::new("src/chatgpt_use/__init__.py");
    println!("cargo::rerun-if-changed={}", init.display());
    let text = std::fs::read_to_string(init).expect("cannot read src/chatgpt_use/__init__.py");
    let version = text
        .lines()
        .find_map(|line| line.strip_prefix("__version__ = \""))
        .and_then(|rest| rest.strip_suffix('"'))
        .expect("src/chatgpt_use/__init__.py must define __version__ = \"<version>\"");
    println!("cargo::rustc-env=CHATGPT_USE_VERSION={version}");
}
