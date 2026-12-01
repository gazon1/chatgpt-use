//! Managed child processes: a real deadline, a clean kill, and no collateral
//! damage to the shared browser.
//!
//! `Command::output()` waits for as long as the child lives. One wedged
//! chrome-use CLI would then hold a whole chatgpt-use turn hostage — the
//! timeout argument was passed in and ignored. Here every child runs under a
//! deadline: SIGTERM, a short grace period, then SIGKILL, and the exit status
//! is always collected.
//!
//! The kill list is one process: the child this call spawned. Nothing below
//! it is signalled — no process group, no tree, no name matching (#37). A
//! `chrome-use` invocation leaves a session daemon behind that belongs to the
//! session, and the browser it drives is the user's own Chrome: killing the
//! tree would take state the invocation does not own (`docs/browser-ownership.md`
//! §1.1). This is the same rule the Python adapter follows, so the two
//! implementations leave the same processes alive and the same processes dead.
//!
//! A signal never travels by pid alone: where the kernel gives a pidfd, the
//! signal goes through that handle, so a pid that was recycled in the
//! meantime cannot be hit.
//!
//! The signal is sent by the kernel itself: no `kill` program is started, so
//! the cleanup cannot be held hostage by a helper that never answers. Every
//! wait is bounded too — a child that survives the kill does not turn the
//! cleanup into the hang it was meant to prevent.

use std::fs::File;
use std::io::Read;
use std::path::{Path, PathBuf};
use std::process::{Child, Command, ExitStatus, Stdio};
use std::sync::atomic::{AtomicU64, Ordering};
use std::time::{Duration, Instant};

#[cfg(target_os = "linux")]
mod pidfd;

/// How long a signalled child may take to exit before it is SIGKILLed.
pub const TERM_GRACE: Duration = Duration::from_secs(2);

/// How often the wait loop looks at the child, the clock and the cancel flag.
const POLL: Duration = Duration::from_millis(20);

/// How long the cleanup waits for the child to be reaped after it was killed.
///
/// The kill is SIGKILL, so the child is gone at once; the bound is there for
/// the case where the kill did not get through.
const REAP_WAIT: Duration = Duration::from_secs(1);

/// How much of a child's output is kept in memory.
const MAX_OUTPUT: u64 = 4 * 1024 * 1024;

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
/// child this call spawned is stopped (SIGTERM, `TERM_GRACE`, SIGKILL) and its
/// exit status is collected. Nothing below it is signalled: the session daemon
/// and the shared browser are not ours (#37).
pub fn run(
    cmd: &mut Command,
    timeout: Duration,
    cancelled: &dyn Fn() -> bool,
) -> Result<Output, RunError> {
    let capture = Capture::attach(cmd).map_err(RunError::Spawn)?;
    let mut child = cmd.spawn().map_err(RunError::Spawn)?;
    let pid = child.id();

    let deadline = Instant::now() + timeout;
    let mut timed_out = false;
    let mut was_cancelled = false;
    let finished = loop {
        match child.try_wait() {
            Ok(Some(status)) => break Some(status),
            Ok(None) => {}
            Err(e) => {
                let _ = stop_child(&mut child);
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
        None => stop_child(&mut child),
    };
    let (stdout, stderr) = capture.read();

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

/// Where the child's output goes.
///
/// A pipe needs a reader thread that only ends at EOF — and a process we
/// deliberately spared (the browser) can hold the write end open for the whole
/// life of the session, so every timeout would leak a thread and its file
/// descriptor. A file needs no reader at all: the child writes into it, we
/// read whatever is there once the child is gone, and the file goes away with
/// the capture.
struct Capture {
    out: PathBuf,
    err: PathBuf,
}

impl Capture {
    /// Send the child's stdout and stderr to two temporary files.
    fn attach(cmd: &mut Command) -> std::io::Result<Self> {
        let dir = std::env::temp_dir();
        let base = format!(
            "chatgpt-use-proc-{}-{}",
            std::process::id(),
            NEXT_CAPTURE.fetch_add(1, Ordering::Relaxed)
        );
        let out = capture_file(&dir, &base, "out")?;
        let err = capture_file(&dir, &base, "err")?;
        cmd.stdout(Stdio::from(out.file))
            .stderr(Stdio::from(err.file));
        Ok(Self {
            out: out.path,
            err: err.path,
        })
    }

    /// What the child wrote, as far as it got.
    fn read(&self) -> (String, String) {
        (read_capped(&self.out), read_capped(&self.err))
    }
}

/// A temporary file the child writes into.
struct CaptureFile {
    file: File,
    path: PathBuf,
}

/// A fresh, private file for the child's output.
///
/// The temp directory is shared, and the name of the file is only as private
/// as the process id in it: create the file exclusively, so a name that is
/// already taken is never written into, and keep it readable by us alone,
/// because it holds whatever the child says.
fn capture_file(dir: &Path, base: &str, ext: &str) -> std::io::Result<CaptureFile> {
    for attempt in 0..16 {
        let path = dir.join(format!("{base}-{attempt}.{ext}"));
        let mut options = std::fs::OpenOptions::new();
        options.write(true).create_new(true);
        #[cfg(unix)]
        {
            use std::os::unix::fs::OpenOptionsExt;
            options.mode(0o600);
        }
        match options.open(&path) {
            Ok(file) => return Ok(CaptureFile { file, path }),
            // Taken by an earlier run of ours, or by someone else: try the
            // next name rather than writing into a file we did not create.
            Err(e) if e.kind() == std::io::ErrorKind::AlreadyExists => continue,
            Err(e) => return Err(e),
        }
    }
    Err(std::io::Error::new(
        std::io::ErrorKind::AlreadyExists,
        "no free name for the output file",
    ))
}

impl Drop for Capture {
    fn drop(&mut self) {
        let _ = std::fs::remove_file(&self.out);
        let _ = std::fs::remove_file(&self.err);
    }
}

/// The output of one stream, capped so a runaway child cannot eat our memory.
///
/// A capped output is marked: a truncated result that looks like a whole one
/// is worse than a result that says it was cut.
fn read_capped(path: &Path) -> String {
    let Ok(file) = File::open(path) else {
        return String::new();
    };
    let truncated = file
        .metadata()
        .map(|meta| meta.len() > MAX_OUTPUT)
        .unwrap_or(false);
    let mut buf = Vec::new();
    let _ = file.take(MAX_OUTPUT).read_to_end(&mut buf);
    let mut out = String::from_utf8_lossy(&buf).into_owned();
    if truncated {
        out.push_str("\n[the output was cut at 4 MiB]\n");
    }
    out
}

/// Keeps the temporary capture files apart from each other.
static NEXT_CAPTURE: AtomicU64 = AtomicU64::new(0);

// ---- killing ---------------------------------------------------------------

/// What the OS says about a pid: `Some(true)` alive, `Some(false)` gone by the
/// kernel's own word, `None` not known.
#[cfg(unix)]
fn pid_exists(pid: u32) -> Option<bool> {
    // Signal 0 asks the kernel without sending anything.
    let rc = unsafe { libc::kill(pid as libc::c_int, 0) };
    if rc == 0 {
        return Some(true);
    }
    match std::io::Error::last_os_error().raw_os_error() {
        // There is no such process.
        Some(libc::ESRCH) => Some(false),
        // It is there, and we are not allowed to signal it.
        Some(libc::EPERM) => Some(true),
        _ => None,
    }
}

/// Stop the child this call started, then reap it. Nothing below it.
///
/// The only process addressed is the one we spawned: `proc.terminate()`,
/// `TERM_GRACE`, `proc.kill()`, a bounded reap — the same order and the same
/// bounds as the Python adapter's `_reap` (#37). No process group, no tree, no
/// name matching: the `chrome-use` session daemon belongs to the session and
/// outlives the call, and the browser it drives is the user's own (§1.1).
///
/// Returns the child's status, or `None` when it could not be confirmed
/// reaped — the caller has to say so rather than report a cleanup that did not
/// happen.
#[cfg(unix)]
fn stop_child(child: &mut Child) -> Option<ExitStatus> {
    let pid = child.id();
    if let Ok(Some(status)) = child.try_wait() {
        return Some(status);
    }
    // The signal goes by the child's own handle where the kernel gives one: a
    // pid that was handed to somebody else in the meantime cannot be hit.
    #[cfg(target_os = "linux")]
    let handle = pidfd::PidFd::open(pid).ok();
    #[cfg(target_os = "linux")]
    match &handle {
        Some(handle) => {
            let _ = handle.signal(libc::SIGTERM);
        }
        None => {
            let _ = term(child);
        }
    }
    #[cfg(not(target_os = "linux"))]
    let _ = term(child);
    if let Some(status) = wait_until(child, TERM_GRACE) {
        return Some(status);
    }
    // It ignored the terminate. Now it gets killed — through the same handle.
    #[cfg(target_os = "linux")]
    match &handle {
        Some(handle) => {
            let _ = handle.signal(libc::SIGKILL);
        }
        None => {
            let _ = child.kill();
        }
    }
    #[cfg(not(target_os = "linux"))]
    {
        let _ = child.kill();
    }
    wait_bounded(child)
}

/// Ask the child to stop. `Child::kill` is SIGKILL, so SIGTERM is sent by pid.
///
/// The pid is safe to signal without a further check: it is the child we
/// spawned and have not reaped, so the kernel has not handed it to anybody
/// else.
#[cfg(unix)]
fn term(child: &Child) -> std::io::Result<()> {
    let rc = unsafe { libc::kill(child.id() as libc::c_int, libc::SIGTERM) };
    if rc == 0 {
        return Ok(());
    }
    let error = std::io::Error::last_os_error();
    // The child ended between the check and the signal: that is the outcome
    // the signal was after anyway.
    if error.raw_os_error() == Some(libc::ESRCH) {
        return Ok(());
    }
    Err(error)
}

/// Wait for the child up to `limit`, and give back its status if it ended.
fn wait_until(child: &mut Child, limit: Duration) -> Option<ExitStatus> {
    let deadline = Instant::now() + limit;
    loop {
        match child.try_wait() {
            Ok(Some(status)) => return Some(status),
            Ok(None) => {}
            Err(_) => return None,
        }
        if Instant::now() >= deadline {
            return None;
        }
        std::thread::sleep(POLL);
    }
}

/// The status of the child, with a bound.
///
/// `Child::wait()` waits for as long as the child lives, and the kill before
/// it may not have got through. An unbounded wait would turn a cleanup that
/// cannot kill its child into a hang — and the cleanup is what stands between
/// a wedged child and a wedged session.
fn wait_bounded(child: &mut Child) -> Option<ExitStatus> {
    let deadline = Instant::now() + REAP_WAIT;
    loop {
        match child.try_wait() {
            Ok(Some(status)) => return Some(status),
            Ok(None) => {}
            Err(_) => return None,
        }
        if Instant::now() >= deadline {
            // The kill did not get through: the child is still there, and
            // that is worth saying out loud rather than reporting a timeout
            // as if the call were over.
            eprintln!(
                "warning: the child {} is still running after the kill",
                child.id()
            );
            return None;
        }
        std::thread::sleep(POLL);
    }
}

/// Windows can only address the process we started, and nothing below it.
///
/// The same narrowing as unix (#37): `taskkill` without `/T`, so the shared
/// browser and the session daemon are never in the kill list.
#[cfg(windows)]
fn stop_child(child: &mut Child) -> Option<ExitStatus> {
    if matches!(child.try_wait(), Ok(Some(status))) {
        return Some(status);
    }
    let pid = child.id().to_string();
    run_bounded("taskkill.exe", &["/PID", &pid], TASKKILL_LIMIT);
    if wait_until(child, TERM_GRACE).is_some() {
        return child.try_wait().ok().flatten();
    }
    run_bounded("taskkill.exe", &["/PID", &pid, "/F"], TASKKILL_LIMIT);
    wait_bounded(child)
}

/// How long a helper program may take before it is given up on.
#[cfg(windows)]
const TASKKILL_LIMIT: Duration = Duration::from_secs(1);

/// Run a helper program with a deadline.
///
/// The wait for the helper is bounded, and a helper that misses the deadline
/// is killed and reaped with a bound of its own: a cleanup that cannot finish
/// must not become the hang it was meant to prevent.
#[cfg(windows)]
fn run_bounded(program: &str, args: &[&str], limit: Duration) {
    let Ok(mut child) = Command::new(program).args(args).spawn() else {
        return;
    };
    let deadline = Instant::now() + limit;
    loop {
        match child.try_wait() {
            Ok(Some(_)) => return,
            Ok(None) => {}
            Err(_) => return,
        }
        if Instant::now() >= deadline {
            let _ = child.kill();
            let _ = wait_bounded(&mut child);
            return;
        }
        std::thread::sleep(POLL);
    }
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

    /// Whether a process is still there. A zombie is not: it is over, and the
    /// entry outlives it for a moment.
    fn alive(pid: u32) -> bool {
        #[cfg(target_os = "linux")]
        if let Ok(text) = std::fs::read_to_string(format!("/proc/{pid}/stat")) {
            if let Some(close) = text.rfind(')') {
                return text[close + 1..].split_whitespace().next() != Some("Z");
            }
        }
        pid_exists(pid) == Some(true)
    }

    fn read_pid(path: &std::path::Path) -> u32 {
        std::fs::read_to_string(path)
            .unwrap()
            .trim()
            .parse()
            .unwrap()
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

    /// The cleanup stops the child this call started, and nothing below it.
    ///
    /// The mirror of the Python `test_the_cleanup_stops_our_child_and_leaves_its_descendant_alone`
    /// (#37): the descendant is in the same process group as the child, so a
    /// cleanup that signalled the group — or walked the tree — would take it
    /// with it. The proof is the descendant's heartbeat: a heartbeat that keeps
    /// advancing means the process is running, and a pid that is merely there
    /// means nothing, because a zombie has a pid and no life.
    #[test]
    fn the_cleanup_stops_our_child_and_leaves_its_descendant_alone() {
        let dir = temp_dir("descendant");
        let pid_file = dir.join("helper.pid");
        let beat = dir.join("beat");
        // The helper keeps a file growing for as long as it runs.
        let script = format!(
            "sh -c 'while :; do echo x >> {beat}; sleep 0.05; done' & echo $! > {pid_file}; sleep 30",
            beat = beat.display(),
            pid_file = pid_file.display(),
        );
        let mut cmd = sh(&script);
        let spawned = || pid_file.exists() && beat.exists();
        let error = run(&mut cmd, Duration::from_secs(15), &spawned).unwrap_err();
        assert!(matches!(error, RunError::Cancelled { .. }), "{error:?}");

        let helper: u32 = read_pid(&pid_file);
        assert!(alive(helper), "the descendant was killed with the child");

        // And it is still doing work: the heartbeat keeps advancing.
        let before = std::fs::metadata(&beat).unwrap().len();
        let mut grew = false;
        for _ in 0..250 {
            std::thread::sleep(Duration::from_millis(20));
            if std::fs::metadata(&beat).unwrap().len() > before {
                grew = true;
                break;
            }
        }
        assert!(grew, "the descendant stopped working");

        let _ = Command::new("kill")
            .args(["-KILL", &helper.to_string()])
            .status();
        std::fs::remove_dir_all(&dir).unwrap();
    }

    /// A child that ignores the terminate is killed, and the cleanup stays
    /// bounded: the kill is not a promise, so it is waited for, not trusted.
    #[test]
    fn a_child_that_ignores_the_terminate_is_killed_within_the_grace() {
        let mut cmd = sh("trap '' TERM; while :; do sleep 0.05; done");
        let started = Instant::now();
        let error = run(&mut cmd, Duration::from_millis(300), &|| false).unwrap_err();
        let RunError::Timeout { pid, status, .. } = error else {
            panic!("expected a timeout");
        };
        assert_eq!(describe(status), "SIGKILL");
        assert!(
            started.elapsed() < TERM_GRACE + REAP_WAIT + Duration::from_secs(5),
            "the cleanup was not bounded"
        );
        assert!(!alive(pid), "the child survived SIGKILL");
    }

    /// A chatty child must not block on its output: the capture is a file, so
    /// the child never waits for a reader.
    #[test]
    fn a_verbose_child_does_not_deadlock_on_its_output() {
        let mut cmd = sh("i=0; while [ $i -lt 2000 ]; do echo 0123456789012345678901234567890123456789; i=$((i+1)); done");
        let out = run(&mut cmd, Duration::from_secs(30), &|| false).unwrap();
        assert!(
            out.stdout.lines().count() >= 2000,
            "the output was truncated"
        );
    }

    /// A capped output says that it was cut: a truncated result that looks
    /// like a whole one is worse than a result that says it was cut.
    #[test]
    fn a_capped_output_says_that_it_was_cut() {
        let dir = temp_dir("capped");
        let path = dir.join("big");
        let mut file = std::fs::File::create(&path).unwrap();
        {
            use std::io::Write;
            let chunk = vec![b'x'; 1024 * 1024];
            for _ in 0..5 {
                file.write_all(&chunk).unwrap();
            }
        }
        let out = read_capped(&path);
        assert!(
            out.ends_with("[the output was cut at 4 MiB]\n"),
            "the cut is not marked"
        );
        assert!(out.len() < 5 * 1024 * 1024, "the output was not capped");
        std::fs::remove_dir_all(&dir).unwrap();
    }

    /// The output file is ours alone, and a name that is taken is never
    /// written into.
    #[test]
    fn a_capture_file_is_private_and_never_reused() {
        let dir = temp_dir("capture");
        let first = capture_file(&dir, "cgu-capture-test", "out").unwrap();
        let second = capture_file(&dir, "cgu-capture-test", "out").unwrap();
        assert_ne!(first.path, second.path, "the name was reused");
        assert!(first.path.exists());
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            let mode = std::fs::metadata(&first.path).unwrap().permissions().mode();
            assert_eq!(mode & 0o777, 0o600, "the output file is readable by others");
        }
        std::fs::remove_dir_all(&dir).unwrap();
    }
}
