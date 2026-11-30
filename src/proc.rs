//! Managed child processes: a real deadline, a clean kill, and no collateral
//! damage to the shared browser.
//!
//! `Command::output()` waits for as long as the child lives. One wedged
//! chrome-use CLI would then hold a whole chatgpt-use turn hostage — the
//! timeout argument was passed in and ignored. Here every child runs under a
//! deadline: SIGTERM, a short grace period, then SIGKILL, and the exit status
//! is always collected.
//!
//! The kill list is built from the call's OWN process tree (the child and its
//! descendants, in its own process group). The shared Chrome, the browser
//! daemon and other sessions' tabs are never in it — a browser process is
//! excluded by name even if it turns up in the tree.

use std::io::Read;
use std::process::{Child, Command, ExitStatus, Stdio};
use std::sync::mpsc::{self, Receiver};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

/// How long a signalled child may take to exit before it is SIGKILLed.
pub const TERM_GRACE: Duration = Duration::from_secs(2);

/// How often the wait loop looks at the child, the clock and the cancel flag.
const POLL: Duration = Duration::from_millis(20);

/// How long the output of a finished child is waited for.
const READ_GRACE: Duration = Duration::from_millis(250);

/// What a managed run ended in.
#[derive(Debug)]
pub enum RunError {
    /// The deadline passed. The child was killed and its status collected.
    Timeout {
        secs: f64,
        pid: u32,
        status: Option<ExitStatus>,
    },
    /// The caller cancelled. The child was killed the same way.
    Cancelled {
        pid: u32,
        status: Option<ExitStatus>,
    },
    /// The child could not be started at all.
    Spawn(std::io::Error),
    /// The child could not be waited for.
    Wait(std::io::Error),
}

impl std::fmt::Display for RunError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            RunError::Timeout { secs, pid, .. } => {
                write!(f, "timed out after {secs:.1}s (pid {pid})")
            }
            RunError::Cancelled { pid, .. } => write!(f, "cancelled (pid {pid})"),
            RunError::Spawn(e) => write!(f, "could not be started: {e}"),
            RunError::Wait(e) => write!(f, "could not be waited for: {e}"),
        }
    }
}

impl std::error::Error for RunError {}

/// A finished child's output.
#[derive(Debug)]
pub struct Output {
    pub status: ExitStatus,
    pub stdout: String,
    pub stderr: String,
}

/// How a (killed) child ended, for an error message: `SIGKILL`, `exit 3`, …
pub fn describe(status: Option<ExitStatus>) -> String {
    let Some(status) = status else {
        return "status unknown".to_string();
    };
    #[cfg(unix)]
    {
        use std::os::unix::process::ExitStatusExt;
        if let Some(signal) = status.signal() {
            return signal_name(signal);
        }
    }
    match status.code() {
        Some(code) => format!("exit {code}"),
        None => "killed".to_string(),
    }
}

/// The name of a signal, so an error says `SIGKILL` and not `SIG9`.
#[cfg(unix)]
fn signal_name(signal: i32) -> String {
    let name = match signal {
        1 => "SIGHUP",
        2 => "SIGINT",
        3 => "SIGQUIT",
        6 => "SIGABRT",
        9 => "SIGKILL",
        11 => "SIGSEGV",
        13 => "SIGPIPE",
        15 => "SIGTERM",
        _ => return format!("signal {signal}"),
    };
    name.to_string()
}

/// Run `cmd` under a deadline.
///
/// When the deadline passes — or `cancelled` starts returning true — the
/// child and the processes it spawned are killed (SIGTERM, `TERM_GRACE`,
/// SIGKILL) and the exit status is collected, so nothing of that call keeps
/// running behind our back. The shared browser is not part of that tree and
/// is never touched.
pub fn run(
    cmd: &mut Command,
    timeout: Duration,
    cancelled: &dyn Fn() -> bool,
) -> Result<Output, RunError> {
    cmd.stdout(Stdio::piped()).stderr(Stdio::piped());
    #[cfg(unix)]
    {
        use std::os::unix::process::CommandExt;
        // Its own process group: the kill below can then address THIS call's
        // processes exactly, and never a group the browser belongs to.
        cmd.process_group(0);
    }

    let mut child = cmd.spawn().map_err(RunError::Spawn)?;
    let pid = child.id();
    // Drain both pipes while the child runs: a full pipe buffer would
    // otherwise block the child forever.
    let out = child.stdout.take().map(drain);
    let err = child.stderr.take().map(drain);

    let deadline = Instant::now() + timeout;
    let mut timed_out = false;
    let mut was_cancelled = false;
    let finished = loop {
        match child.try_wait() {
            Ok(Some(status)) => break Some(status),
            Ok(None) => {}
            Err(e) => {
                let _ = kill_tree(&mut child, pid);
                return Err(RunError::Wait(e));
            }
        }
        if cancelled() {
            was_cancelled = true;
            break None;
        }
        if Instant::now() >= deadline {
            timed_out = true;
            break None;
        }
        std::thread::sleep(POLL);
    };

    let status = match finished {
        Some(status) => Some(status),
        None => kill_tree(&mut child, pid),
    };
    let stdout = out.map(collect).unwrap_or_default();
    let stderr = err.map(collect).unwrap_or_default();

    if timed_out {
        return Err(RunError::Timeout {
            secs: timeout.as_secs_f64(),
            pid,
            status,
        });
    }
    if was_cancelled {
        return Err(RunError::Cancelled { pid, status });
    }
    Ok(Output {
        status: status.expect("a child that exited has a status"),
        stdout,
        stderr,
    })
}

/// Read a pipe to its end on its own thread.
///
/// The bytes are collected in a shared buffer, so the caller can take what
/// has arrived so far even if the pipe is still open.
fn drain(mut pipe: impl Read + Send + 'static) -> (Arc<Mutex<Vec<u8>>>, Receiver<()>) {
    let buf = Arc::new(Mutex::new(Vec::new()));
    let (tx, rx) = mpsc::channel();
    let sink = buf.clone();
    std::thread::spawn(move || {
        let mut chunk = [0u8; 8192];
        loop {
            match pipe.read(&mut chunk) {
                Ok(0) | Err(_) => break,
                Ok(n) => sink.lock().unwrap().extend_from_slice(&chunk[..n]),
            }
        }
        let _ = tx.send(());
    });
    (buf, rx)
}

/// What a pipe has to say, without waiting for it forever.
///
/// A process we deliberately spared — the browser — can hold the pipe open
/// long after the child is gone. Waiting for the end of the stream would
/// hand the deadline back to exactly the process the deadline is there to
/// bound, so the wait is short and whatever arrived is used.
fn collect((buf, done): (Arc<Mutex<Vec<u8>>>, Receiver<()>)) -> String {
    let _ = done.recv_timeout(READ_GRACE);
    let bytes = buf.lock().map(|b| b.clone()).unwrap_or_default();
    String::from_utf8_lossy(&bytes).into_owned()
}

// ---- killing ---------------------------------------------------------------

/// Kill the child and the processes it spawned, then reap it.
///
/// The list of processes is taken BEFORE the first signal, while the tree is
/// still intact; children are signalled before the parent, so a helper is not
/// orphaned by its parent dying first.
fn kill_tree(child: &mut Child, pid: u32) -> Option<ExitStatus> {
    let owned = owned_processes(pid);
    for target in owned.iter().rev() {
        signal_term(*target);
    }
    let grace_end = Instant::now() + TERM_GRACE;
    while Instant::now() < grace_end {
        if matches!(child.try_wait(), Ok(Some(_))) {
            break;
        }
        std::thread::sleep(POLL);
    }
    for target in &owned {
        if alive(*target) {
            signal_kill(*target);
        }
    }
    // The root is ours to end whatever happened to the signals above — the
    // `kill` binary may be missing, `Child::kill` cannot.
    let _ = child.kill();
    child.wait().ok()
}

/// The processes that belong to `root`: itself and its descendants.
///
/// Nothing outside that tree is ever killed, so the browser daemon (a
/// long-lived process of its own) and other sessions' tabs stay alive. Two
/// things are dropped from the list even when they do show up inside the
/// tree: a browser process (Chrome is shared and must survive) and a daemon
/// that detached into a process group of its own (the browser daemon is
/// exactly that).
#[cfg(unix)]
fn owned_processes(root: u32) -> Vec<u32> {
    let table = process_table();
    let mut owned = vec![root];
    let mut frontier = vec![root];
    while let Some(parent) = frontier.pop() {
        for proc in &table {
            if proc.ppid == parent && !owned.contains(&proc.pid) {
                owned.push(proc.pid);
                frontier.push(proc.pid);
            }
        }
    }
    owned.retain(|pid| {
        let Some(proc) = table.iter().find(|p| p.pid == *pid) else {
            return true;
        };
        if is_browser(&proc.comm) {
            return false;
        }
        // A descendant that leads a process group of its own is a daemon that
        // detached from us — the browser daemon is exactly that, and it is
        // not ours to kill.
        if *pid != root && proc.pgid == proc.pid && proc.comm.contains("chrome-use") {
            return false;
        }
        true
    });
    owned
}

/// Chrome, Chromium and their crash handlers are shared: never kill them.
///
/// `chrome-use` itself is the CLI we DO own and kill, hence the exception.
#[cfg(unix)]
fn is_browser(comm: &str) -> bool {
    let comm = comm.to_ascii_lowercase();
    comm.contains("chrom") && !comm.contains("chrome-use")
}

/// One process as the OS sees it.
#[cfg(unix)]
struct Proc {
    pid: u32,
    ppid: u32,
    pgid: u32,
    comm: String,
}

/// Every process on the machine, as far as we can see it.
#[cfg(target_os = "linux")]
fn process_table() -> Vec<Proc> {
    let Ok(entries) = std::fs::read_dir("/proc") else {
        return Vec::new();
    };
    let mut table = Vec::new();
    for entry in entries.flatten() {
        let name = entry.file_name();
        let Some(pid) = name.to_str().and_then(|n| n.parse::<u32>().ok()) else {
            continue;
        };
        if let Some(proc) = read_proc(pid) {
            table.push(proc);
        }
    }
    table
}

/// `/proc/<pid>/stat`: the command name, the parent and the process group.
#[cfg(target_os = "linux")]
fn read_proc(pid: u32) -> Option<Proc> {
    let text = std::fs::read_to_string(format!("/proc/{pid}/stat")).ok()?;
    // The command name is parenthesised and may contain spaces and parens,
    // so the fields after it start after the LAST ')'.
    let close = text.rfind(')')?;
    let open = text.find('(')?;
    let comm = text[open + 1..close].to_string();
    let fields: Vec<&str> = text[close + 1..].split_whitespace().collect();
    // fields: state, ppid, pgrp, ...
    let ppid = fields.get(1)?.parse().ok()?;
    let pgid = fields.get(2)?.parse().ok()?;
    Some(Proc {
        pid,
        ppid,
        pgid,
        comm,
    })
}

/// No /proc on this unix: ask `ps` instead.
#[cfg(all(unix, not(target_os = "linux")))]
fn process_table() -> Vec<Proc> {
    let Ok(out) = Command::new("ps")
        .args(["-eo", "pid=,ppid=,pgid=,comm="])
        .output()
    else {
        return Vec::new();
    };
    let text = String::from_utf8_lossy(&out.stdout);
    let mut table = Vec::new();
    for line in text.lines() {
        let mut parts = line.trim().splitn(4, char::is_whitespace);
        let (Some(pid), Some(ppid), Some(pgid)) = (parts.next(), parts.next(), parts.next()) else {
            continue;
        };
        let (Ok(pid), Ok(ppid), Ok(pgid)) = (
            pid.trim().parse::<u32>(),
            ppid.trim().parse::<u32>(),
            pgid.trim().parse::<u32>(),
        ) else {
            continue;
        };
        table.push(Proc {
            pid,
            ppid,
            pgid,
            comm: parts.next().unwrap_or("").trim().to_string(),
        });
    }
    table
}

/// Whether a process is still there.
#[cfg(target_os = "linux")]
fn alive(pid: u32) -> bool {
    std::path::Path::new(&format!("/proc/{pid}")).exists()
}

#[cfg(all(unix, not(target_os = "linux")))]
fn alive(pid: u32) -> bool {
    process_table().iter().any(|p| p.pid == pid)
}

/// Ask a process to stop.
#[cfg(unix)]
fn signal_term(pid: u32) {
    let _ = Command::new("kill")
        .args(["-TERM", &pid.to_string()])
        .status();
}

/// Stop a process that did not.
#[cfg(unix)]
fn signal_kill(pid: u32) {
    let _ = Command::new("kill")
        .args(["-KILL", &pid.to_string()])
        .status();
}

/// Windows has no signals: kill the tree the way the shell tool does.
#[cfg(windows)]
fn signal_term(pid: u32) {
    let _ = Command::new("taskkill.exe")
        .args(["/PID", &pid.to_string(), "/T"])
        .status();
}

#[cfg(windows)]
fn signal_kill(pid: u32) {
    let _ = Command::new("taskkill.exe")
        .args(["/PID", &pid.to_string(), "/T", "/F"])
        .status();
}

#[cfg(windows)]
fn owned_processes(root: u32) -> Vec<u32> {
    vec![root]
}

#[cfg(windows)]
fn alive(pid: u32) -> bool {
    Command::new("tasklist.exe")
        .args(["/FI", &format!("PID eq {pid}")])
        .output()
        .map(|o| String::from_utf8_lossy(&o.stdout).contains(&pid.to_string()))
        .unwrap_or(false)
}

// ---- tests ------------------------------------------------------------------

#[cfg(all(test, unix))]
mod tests {
    use super::*;

    fn sh(script: &str) -> Command {
        let mut cmd = Command::new("sh");
        cmd.args(["-c", script]);
        cmd
    }

    fn temp_dir(tag: &str) -> std::path::PathBuf {
        let dir = std::env::temp_dir().join(format!("cgu-proc-{}-{tag}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).unwrap();
        dir
    }

    #[test]
    fn a_normal_run_returns_stdout_and_a_status() {
        let mut cmd = sh("echo hello");
        let out = run(&mut cmd, Duration::from_secs(10), &|| false).unwrap();
        assert!(out.status.success());
        assert_eq!(out.stdout.trim(), "hello");
    }

    #[test]
    fn a_hung_child_is_killed_at_the_deadline() {
        let mut cmd = sh("sleep 30");
        let started = Instant::now();
        let error = run(&mut cmd, Duration::from_millis(300), &|| false).unwrap_err();
        let RunError::Timeout { secs, pid, status } = error else {
            panic!("expected a timeout");
        };
        assert!(secs >= 0.3, "{secs}");
        assert!(
            started.elapsed() < Duration::from_secs(10),
            "the deadline did not bound the run"
        );
        assert!(!alive(pid), "the hung child is still running");
        assert_eq!(describe(status), "SIGTERM");
    }

    #[test]
    fn a_child_that_ignores_sigterm_dies_by_sigkill() {
        // The shell ignores SIGTERM and keeps spawning children, so only
        // SIGKILL can end it.
        let mut cmd = sh("trap '' TERM; while :; do sleep 0.05; done");
        let error = run(&mut cmd, Duration::from_millis(300), &|| false).unwrap_err();
        let RunError::Timeout { pid, status, .. } = error else {
            panic!("expected a timeout");
        };
        assert_eq!(describe(status), "SIGKILL");
        assert!(!alive(pid), "the child survived SIGKILL");
    }

    #[test]
    fn a_cancelled_run_kills_the_child() {
        let mut cmd = sh("sleep 30");
        let error = run(&mut cmd, Duration::from_secs(30), &|| true).unwrap_err();
        let RunError::Cancelled { pid, .. } = error else {
            panic!("expected a cancellation");
        };
        assert!(!alive(pid), "the cancelled child is still running");
    }

    /// The processes of THIS call go; the browser and the browser daemon do
    /// not — even when they show up inside the call's own tree.
    #[test]
    fn helpers_are_killed_and_a_browser_is_not() {
        let dir = temp_dir("browser");
        let browser = dir.join("chromium");
        std::fs::copy("/bin/sleep", &browser).unwrap();
        // The daemon: the same binary under the name the CLI has, but
        // detached into a process group of its own.
        let daemon = dir.join("chrome-use");
        std::fs::copy("/bin/sleep", &daemon).unwrap();
        for path in [&browser, &daemon] {
            let mut perms = std::fs::metadata(path).unwrap().permissions();
            std::os::unix::fs::PermissionsExt::set_mode(&mut perms, 0o755);
            std::fs::set_permissions(path, perms).unwrap();
        }
        let helper_pid_file = dir.join("helper.pid");
        let browser_pid_file = dir.join("browser.pid");
        let daemon_pid_file = dir.join("daemon.pid");
        let script = format!(
            "sleep 30 & echo $! > {helper}; \
             {browser} 30 & echo $! > {browser_pid}; \
             setsid sh -c 'echo $$ > {daemon_pid}; exec {daemon} 30' & \
             sleep 30",
            helper = helper_pid_file.display(),
            browser = browser.display(),
            browser_pid = browser_pid_file.display(),
            daemon = daemon.display(),
            daemon_pid = daemon_pid_file.display(),
        );

        let mut cmd = sh(&script);
        let error = run(&mut cmd, Duration::from_millis(300), &|| false).unwrap_err();
        assert!(matches!(error, RunError::Timeout { .. }), "{error:?}");

        let helper: u32 = std::fs::read_to_string(&helper_pid_file)
            .unwrap()
            .trim()
            .parse()
            .unwrap();
        let browser_pid: u32 = std::fs::read_to_string(&browser_pid_file)
            .unwrap()
            .trim()
            .parse()
            .unwrap();
        let daemon_pid: u32 = std::fs::read_to_string(&daemon_pid_file)
            .unwrap()
            .trim()
            .parse()
            .unwrap();
        assert!(!alive(helper), "a helper of this call is still running");
        assert!(alive(browser_pid), "the browser must not be killed");
        assert!(alive(daemon_pid), "the browser daemon must not be killed");

        for pid in [browser_pid, daemon_pid] {
            let _ = Command::new("kill")
                .args(["-KILL", &pid.to_string()])
                .status();
        }
        std::fs::remove_dir_all(&dir).unwrap();
    }

    /// A chatty child must not block on a full pipe: its output is drained
    /// while it runs.
    #[test]
    fn a_verbose_child_does_not_deadlock_on_a_full_pipe() {
        let mut cmd = sh("i=0; while [ $i -lt 2000 ]; do echo 0123456789012345678901234567890123456789; i=$((i+1)); done");
        let out = run(&mut cmd, Duration::from_secs(30), &|| false).unwrap();
        assert!(
            out.stdout.lines().count() >= 2000,
            "the output was truncated"
        );
    }
}
