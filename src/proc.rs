//! Managed child processes: a real deadline, a clean kill, and no collateral
//! damage to the shared browser.
//!
//! `Command::output()` waits for as long as the child lives. One wedged
//! chrome-use CLI would then hold a whole chatgpt-use turn hostage — the
//! timeout argument was passed in and ignored. Here every child runs under a
//! deadline: SIGTERM, a short grace period, then SIGKILL, and the exit status
//! is always collected.
//!
//! The kill list is built from the call's OWN process tree and its own
//! process group (the child and its descendants). The shared Chrome, the
//! browser daemon and other sessions' tabs are never in it — a browser
//! process is excluded by name even if it turns up in the tree, and so is
//! everything below it: the daemon's own helpers belong to the daemon.
//!
//! A signal never travels by pid alone: where the kernel gives a pidfd, the
//! signal goes through that handle, so a pid that was recycled in the
//! meantime cannot be hit. Everywhere else the identity of the process (when
//! it started) is looked at right before the signal.
//!
//! The signal is sent by the kernel itself: no `kill` program is started, so
//! the cleanup cannot be held hostage by a helper that never answers. Every
//! wait is bounded too — a child that survives the kill does not turn the
//! cleanup into the hang it was meant to prevent.
//!
//! Windows is the exception: it cannot give us the tree without a dependency
//! this project does not have, so only the process we started is stopped
//! there.

use std::fs::File;
use std::io::Read;
use std::path::{Path, PathBuf};
use std::process::{Child, Command, ExitStatus, Stdio};
use std::sync::atomic::{AtomicU64, Ordering};
use std::time::{Duration, Instant};

// The walk of /proc runs beside the call, to give it a deadline of its own.
#[cfg(target_os = "linux")]
use std::sync::atomic::AtomicBool;
#[cfg(target_os = "linux")]
use std::sync::Mutex;

#[cfg(target_os = "linux")]
mod pidfd;

/// How long a signalled child may take to exit before it is SIGKILLed.
pub const TERM_GRACE: Duration = Duration::from_secs(2);

/// How often the wait loop looks at the child, the clock and the cancel flag.
const POLL: Duration = Duration::from_millis(20);

/// How often the process tree is looked at again while a signalled child is
/// given its grace period: it may be spawning the whole time.
const RESCAN: Duration = Duration::from_millis(200);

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
/// child and the processes it spawned are killed (SIGTERM, `TERM_GRACE`,
/// SIGKILL) and the exit status is collected, so nothing of that call keeps
/// running behind our back. The shared browser is not part of that tree and
/// is never touched.
pub fn run(
    cmd: &mut Command,
    timeout: Duration,
    cancelled: &dyn Fn() -> bool,
) -> Result<Output, RunError> {
    let capture = Capture::attach(cmd).map_err(RunError::Spawn)?;
    #[cfg(unix)]
    {
        use std::os::unix::process::CommandExt;
        // Its own process group: the kill below can then address THIS call's
        // processes exactly, and never a group the browser belongs to.
        cmd.process_group(0);
    }

    let mut child = cmd.spawn().map_err(RunError::Spawn)?;
    let pid = child.id();
    // The handle to the exact child is taken right here: while it is held,
    // the number is not handed to anybody else, so the tree is walked by the
    // child's own pid and never by a stranger's.
    #[cfg(target_os = "linux")]
    let handle = pidfd::PidFd::open(pid).ok();
    #[cfg(not(target_os = "linux"))]
    let handle: Option<RootHandle> = None;

    let deadline = Instant::now() + timeout;
    let mut timed_out = false;
    let mut was_cancelled = false;
    let finished = loop {
        match child.try_wait() {
            Ok(Some(status)) => break Some(status),
            Ok(None) => {}
            Err(e) => {
                let _ = kill_tree(&mut child, pid, handle);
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
        None => kill_tree(&mut child, pid, handle),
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

/// A handle to the exact child, where the kernel gives one.
#[cfg(target_os = "linux")]
type RootHandle = pidfd::PidFd;

// The platforms that do not give a handle have nothing to keep.
#[cfg(not(target_os = "linux"))]
type RootHandle = ();

/// Kill the child and the processes it spawned, then reap it.
///
/// The list of processes is taken BEFORE the first signal, while the tree is
/// still intact; the child is signalled before its helpers, so that it cannot
/// spawn any more of them.
///
/// The list is looked at again while the child is given its grace period: a
/// child that ignores SIGTERM keeps spawning, and the processes it spawns in
/// the meantime are as much ours as the ones it had already spawned. The
/// child is stopped before the last round, so that nothing can be spawned
/// behind our back once the list is complete.
///
/// The child is not reaped before the last sweep: a reaped pid is a pid the
/// kernel may hand to somebody else, and this call looks for processes by
/// that number.
#[cfg_attr(not(target_os = "linux"), allow(unused_variables))]
fn kill_tree(child: &mut Child, pid: u32, handle: Option<RootHandle>) -> Option<ExitStatus> {
    let mut table = snapshot();
    // The child itself, as a target. The handle was taken right after the
    // spawn: it refers to that exact process, and while it is held the
    // number cannot be handed to somebody else.
    let mut root = root_target(&table, pid);
    #[cfg(target_os = "linux")]
    if let Some(handle) = handle {
        let target = root.get_or_insert_with(|| Target::new(pid, pid, String::new(), None));
        target.pidfd = Some(handle);
    }
    // The tree of the child is walked only while the child is confirmed to be
    // ours: a pid that was handed to somebody else must not drag a stranger's
    // tree into our kill list. The group is ours by construction — the child
    // leads it, and the kernel keeps its number reserved while the group
    // lives, so the group is ours even after the child is gone.
    let ours = root_is_ours(&table, root.as_ref());
    // The processes that are ours: the tree of the child and the rest of its
    // own process group. The child itself is kept apart — its identity is
    // what says that the pid still belongs to us.
    let mut owned = owned_processes(&table, pid, ours);
    for target in owned.iter_mut() {
        attach(target);
    }
    if let Some(target) = root.as_mut() {
        attach(target);
    }

    // The child is stopped first: while it lives it can still spawn, and
    // whatever it spawns would outlive the call. Its helpers are stopped
    // right after, so none of them is left behind when it goes.
    if let Some(root) = &root {
        signal_term(&table, root);
    }
    for target in owned.iter().rev() {
        signal_term(&table, target);
    }

    // The exit status of a child that ended on its own, and whether the root
    // is over. The two are kept apart: the root leaving first does not
    // shorten the grace period its helpers are given.
    let mut ended: Option<ExitStatus> = None;
    let mut root_gone = false;
    let grace_end = Instant::now() + TERM_GRACE;
    let mut next_scan = Instant::now() + RESCAN;
    while Instant::now() < grace_end {
        // The child is looked for in the process table and not waited for:
        // waiting would reap it, and a reaped pid is a pid that can be
        // handed to somebody else while this call is still looking for
        // processes by that number.
        if !root_gone && child_is_gone(child, &table, pid, root.as_ref()) {
            root_gone = true;
            ended = ended_status(child);
        }
        // The helpers get the same grace period as the root: the root going
        // away first does not shorten the time they have to stop on their own.
        // Only proof that a helper is gone ends the wait: a helper whose
        // state nobody can vouch for is given the whole grace period and a
        // final attempt at the end.
        if root_gone
            && owned
                .iter()
                .all(|target| target_life(&table, target) == Life::Gone)
        {
            break;
        }
        if Instant::now() >= next_scan {
            next_scan = Instant::now() + RESCAN;
            table = snapshot();
            // New helpers are only collected while the pid still names the
            // child we started: a pid that was handed to somebody else must
            // not drag a stranger's tree into our kill list.
            if root_is_ours(&table, root.as_ref()) {
                take_new(&mut owned, &table, pid);
            }
        }
        std::thread::sleep(POLL);
    }
    // The root goes first: while it lives it can still spawn, and whatever it
    // spawns would outlive the call. A child that is already over is not
    // killed: the kill would replace the exit code of a process that ended on
    // its own with the code of the signal.
    if !root_gone {
        kill_root(child, root.as_ref(), &table);
    }
    // The child is not reaped yet, so its pid is still its own: the group is
    // still ours and can be collected one last time.
    table = snapshot();
    if root_is_ours(&table, root.as_ref()) {
        take_new(&mut owned, &table, pid);
    }
    for target in owned.iter().rev() {
        signal_kill(&table, target);
    }
    // The child itself, in case `Child::kill` did not get through.
    if let Some(root) = &root {
        signal_kill(&table, root);
    }
    // And once more: a helper that was still spawning when its parent died
    // may have left a child of its own behind.
    table = snapshot();
    if root_is_ours(&table, root.as_ref()) {
        take_new(&mut owned, &table, pid);
    }
    for target in owned.iter().rev() {
        signal_kill(&table, target);
    }
    // The status of a child that ended on its own is the one it ended with: a
    // child that is killed afterwards would report the signal instead of the
    // code it had already left with. Where the status was not read in time
    // (a unix child cannot be read without reaping it, and reaping it early
    // would give its pid away), the wait at the end is the only source.
    ended.or_else(|| wait_bounded(child))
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

/// The status of a child that has ended.
///
/// Windows keeps the status in the handle it holds, so it can be read at any
/// time. On unix the status only exists once the child is reaped, and it is
/// not reaped before the last sweep: a reaped pid is a pid the kernel may
/// hand to somebody else while this call is still looking for processes by
/// that number.
#[cfg(windows)]
fn ended_status(child: &mut Child) -> Option<ExitStatus> {
    child.try_wait().ok().flatten()
}

#[cfg(unix)]
fn ended_status(_child: &mut Child) -> Option<ExitStatus> {
    None
}

/// What is known about the life of a process.
///
/// The difference between "gone" and "not known" is the whole point: a
/// process that a listing did not show is not a process that ended, and
/// treating it as one leaves it running.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
// Windows cannot tell the states apart and only ever says "not known".
#[cfg_attr(windows, allow(dead_code))]
enum Life {
    /// It is running.
    Alive,
    /// It is gone: the kernel said so, and that is the only proof of death.
    Gone,
    /// Nobody said: this is not evidence of anything.
    Unknown,
}

/// What the kernel says about the process behind the target.
///
/// Where the kernel gives a handle to the exact process, the handle is the
/// answer: it refers to that process and to nobody else, alive or gone.
/// Elsewhere the kernel is asked about the pid directly — "no such process"
/// is a proof of death, and any other answer is not.
#[cfg(unix)]
fn target_life(table: &Snapshot, target: &Target) -> Life {
    // A zombie is over: it only waits to be reaped, and it still holds its
    // pid.
    if is_zombie(table, target) {
        return Life::Gone;
    }
    #[cfg(target_os = "linux")]
    if let Some(handle) = &target.pidfd {
        match handle.probe() {
            Some(true) => return Life::Alive,
            Some(false) => return Life::Gone,
            // The kernel did not answer: that is not evidence of anything.
            None => {}
        }
    }
    match pid_exists(target.pid) {
        Some(true) => Life::Alive,
        Some(false) => Life::Gone,
        None => Life::Unknown,
    }
}

/// Windows cannot read the process table, and the only process it addresses
/// is the one we started — whose end is seen by waiting for it. So there is
/// nothing to look up here.
#[cfg(windows)]
fn target_life(_table: &Snapshot, _target: &Target) -> Life {
    Life::Unknown
}

/// What the kernel says about a pid.
///
/// `Some(true)` — the pid names a process. `Some(false)` — there is no such
/// process: the kernel said so, and that is the only proof of death.
/// `None` — the kernel did not answer, and that is not evidence of anything.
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

/// Whether the pid still names the process we listed.
///
/// The start time tells two processes apart where the OS gives it. Elsewhere
/// the group and the command name are what we have to go by, and a listing
/// that does not show the pid says nothing either way — so the answer there
/// is "not known", not "no".
#[cfg(unix)]
fn identity_matches(_table: &Snapshot, target: &Target) -> Option<bool> {
    #[cfg(target_os = "linux")]
    {
        // /proc knows a single process exactly, and asking it costs nothing.
        match read_proc(target.pid) {
            Some(proc) => Some(same_process(&proc, target)),
            // /proc has nothing for this pid. That is proof of death only
            // when the kernel says so: a read that failed for another reason
            // says nothing about the identity, and the answer stays unknown.
            None => match pid_exists(target.pid) {
                Some(false) => Some(false),
                _ => None,
            },
        }
    }
    #[cfg(not(target_os = "linux"))]
    {
        match _table.iter().find(|proc| proc.pid == target.pid) {
            Some(proc) => Some(same_process(proc, target)),
            // The listing does not show it: nothing is known.
            None => None,
        }
    }
}

/// Add the processes that are not in the list yet, and ask them to stop.
///
/// The tree is walked here: the caller only comes this way while the child
/// is confirmed to be ours.
fn take_new(owned: &mut Vec<Target>, table: &Snapshot, root: u32) {
    for mut target in owned_processes(table, root, true) {
        if owned.iter().any(|known| known.pid == target.pid) {
            continue;
        }
        attach(&mut target);
        signal_term(table, &target);
        owned.push(target);
    }
}

/// The child itself, as a target.
///
/// The entry is taken from the listing where the listing has it, and read
/// straight from /proc where it does not: the walk of /proc is given a
/// deadline, and a listing that ran out of time must not cost us the child
/// itself.
#[cfg(unix)]
fn root_target(table: &Snapshot, pid: u32) -> Option<Target> {
    let proc = table.iter().find(|proc| proc.pid == pid).cloned();
    #[cfg(target_os = "linux")]
    let proc = proc.or_else(|| read_proc(pid));
    proc.map(|proc| Target::new(proc.pid, proc.pgid, proc.comm.clone(), proc.start))
}

/// Windows cannot tell one process from another, so the child is the only
/// one that can be named.
#[cfg(windows)]
fn root_target(_table: &Snapshot, pid: u32) -> Option<Target> {
    Some(Target::new(pid, 0, String::new(), None))
}

/// Whether the pid still names the child we started.
///
/// The tree is walked by the child's pid, so the pid has to be the child's.
///
/// Where the kernel gave a handle to the child, the handle is the answer:
/// while it is alive the pid is the child's, recycled or not. But a handle
/// that does not answer is not proof of anything — it says neither that the
/// child is alive nor that it is gone — so the identity of the process is
/// looked at instead. An answer of "not known" is never taken for ours: a
/// tree that belongs to somebody else must not be walked.
#[cfg(unix)]
fn root_is_ours(table: &Snapshot, root: Option<&Target>) -> bool {
    let Some(root) = root else {
        return false;
    };
    #[cfg(target_os = "linux")]
    {
        if let Some(handle) = &root.pidfd {
            match handle.probe() {
                // The handle refers to the exact process: it is the child.
                Some(true) => return true,
                // The kernel says the process is gone: the pid may belong to
                // somebody else now, and the tree is not ours to walk.
                Some(false) => return false,
                // The kernel did not answer: that is not proof of anything,
                // so the identity is looked at instead.
                None => {}
            }
        }
    }
    // The start time tells the two apart where the OS gives it. Elsewhere
    // the group and the command name are what we have to go by.
    matches!(identity_matches(table, root), Some(true))
}

/// Windows addresses the child by pid and by nothing else.
#[cfg(windows)]
fn root_is_ours(_table: &Snapshot, _root: Option<&Target>) -> bool {
    true
}

/// Stop the child itself.
///
/// `Child::kill()` signals by pid, and a pid that was handed to somebody
/// else in the meantime would kill a stranger: a child of a parent that
/// ignores SIGCHLD is reaped without ever becoming a zombie, and its number
/// can be reused while this call is still looking at it. The handle to the
/// exact process is used where the kernel gives one, and without a handle
/// the identity of the child is confirmed right before the signal — a pid
/// that cannot be confirmed is not ours to kill.
#[cfg(unix)]
fn kill_root(child: &mut Child, root: Option<&Target>, table: &Snapshot) {
    #[cfg(target_os = "linux")]
    if let Some(handle) = root.and_then(|root| root.pidfd.as_ref()) {
        match handle.signal(libc::SIGKILL) {
            Ok(()) => return,
            // The process is gone: there is nobody left to stop.
            Err(e) if e.raw_os_error() == Some(libc::ESRCH) => return,
            Err(e) => warn_by_pid(&format!(
                "the handle of the child of this call did not take the signal ({e}); \
                 it is signalled by pid, after its identity was checked"
            )),
        }
    }
    if let Some(root) = root {
        match identity_matches(table, root) {
            Some(true) => {}
            // The pid names another process now, or nothing at all.
            Some(false) => return,
            // The identity could not be confirmed, and an unverified pid is
            // not ours to kill. That is worth saying out loud rather than
            // passing for a clean sweep.
            None => {
                warn_by_pid(&format!(
                    "the identity of the child {} of this call could not be confirmed; \
                     it is not killed, so it may have outlived the call",
                    child.id()
                ));
                return;
            }
        }
    }
    let _ = child.kill();
}

/// Windows keeps the child in a handle, so its pid cannot be handed to
/// somebody else while that handle is open: the child can be stopped by pid.
#[cfg(windows)]
fn kill_root(child: &mut Child, _root: Option<&Target>, _table: &Snapshot) {
    let _ = child.kill();
}

/// Whether the child is over.
///
/// The child is looked for in the process table and not waited for: waiting
/// would reap it, and a reaped pid is a pid the kernel may hand to somebody
/// else while this call is still looking for processes by that number.
///
/// Where the kernel gives a handle to the child, the handle is asked as well:
/// a child that was reaped by a parent that ignores SIGCHLD never becomes a
/// zombie, and the kernel saying "no such process" is proof that it is over.
#[cfg(unix)]
fn child_is_gone(_child: &mut Child, table: &Snapshot, pid: u32, root: Option<&Target>) -> bool {
    #[cfg(target_os = "linux")]
    if let Some(handle) = root.and_then(|root| root.pidfd.as_ref()) {
        // The handle refers to the exact process: "no such process" means it
        // is over, and a zombie still answers, so it is not taken for one.
        if matches!(handle.probe(), Some(false)) {
            return true;
        }
    }
    // Only positive evidence counts. A child that the table does not show is
    // a child the listing did not show us — a listing that failed, or one
    // that was cut short — and that is not evidence of anything: taking such
    // a child for one that ended would leave it running.
    //
    // A zombie is over: it only waits to be reaped, and it still holds
    // its pid.
    matches!(
        table
            .iter()
            .find(|proc| proc.pid == pid)
            .and_then(|proc| proc.state),
        Some('Z')
    )
}

/// Windows cannot read the process table, so the child is waited for there.
/// Its handle keeps its pid reserved, so the pid cannot be handed to
/// somebody else while this call is still running.
#[cfg(windows)]
fn child_is_gone(child: &mut Child, _table: &Snapshot, _pid: u32, _root: Option<&Target>) -> bool {
    matches!(child.try_wait(), Ok(Some(_)))
}

/// Give the target a handle to the exact process it names.
///
/// The handle is what the signal goes through: a pid is a name that gets
/// reused, a handle is not. Where the kernel does not give one, the target
/// keeps its pid and the identity is looked at before every signal instead.
#[cfg(target_os = "linux")]
fn attach(target: &mut Target) {
    // A handle that is already there refers to the exact process: it is not
    // replaced by another one.
    if target.pidfd.is_some() {
        return;
    }
    let handle = match pidfd::PidFd::open(target.pid) {
        Ok(handle) => handle,
        // The kernel is too old for pidfds: the pid is the only handle there
        // is, and the identity is looked at before every signal instead.
        Err(error) if error.is_unsupported() => return,
        // The process is gone: there is nobody left to signal.
        Err(error) if error.is_gone() => return,
        // The handle could not be taken for any other reason. The signal
        // still goes out by pid, but the guarantee is weaker, and that is
        // worth saying out loud instead of failing quietly.
        Err(error) => {
            warn_by_pid(&format!(
                "no handle for a process of this call ({error}); it is signalled by pid, \
                 after its identity was checked"
            ));
            return;
        }
    };
    // The pid may have been recycled between the listing and the open, so
    // the identity is looked at once more: the handle is only kept when it
    // still names the process we listed.
    match read_proc(target.pid) {
        Some(proc) if proc.start == target.start => target.pidfd = Some(handle),
        // The listing did not say when the process started — the `ps`
        // fallback does not know — so the group and the name are what we
        // have, and they are checked against /proc. The start time is taken
        // from there, so that the handle is kept and the signal travels
        // through it instead of by a pid that could be recycled in the
        // meantime.
        Some(proc)
            if target.start.is_none() && proc.pgid == target.pgid && proc.comm == target.comm =>
        {
            target.start = proc.start;
            target.pidfd = Some(handle);
        }
        _ => {}
    }
}

/// Say once that a signal could not travel by handle.
///
/// The same thing is worth saying once, not once per process: the point is
/// that the guarantee is weaker, not which process it happened to.
#[cfg(unix)]
fn warn_by_pid(reason: &str) {
    static WARNED: std::sync::Mutex<Vec<String>> = std::sync::Mutex::new(Vec::new());
    let mut warned = WARNED
        .lock()
        .unwrap_or_else(|poisoned| poisoned.into_inner());
    if warned.iter().any(|seen| seen == reason) {
        return;
    }
    warned.push(reason.to_string());
    eprintln!("warning: {reason}");
}

/// No handle to give: the identity is looked at before every signal instead.
#[cfg(not(target_os = "linux"))]
fn attach(_target: &mut Target) {}

/// What we know about the processes on the machine right now.
///
/// On unix this is the whole table; Windows only ever addresses the process
/// we started, so it needs no table at all.
#[cfg(unix)]
type Snapshot = Vec<Proc>;
#[cfg(windows)]
type Snapshot = ();

/// A fresh look at the processes on the machine.
#[cfg(unix)]
fn snapshot() -> Snapshot {
    process_table()
}

#[cfg(windows)]
fn snapshot() -> Snapshot {}

/// Whether the process behind the target is a zombie: it is over and only
/// waits to be reaped.
///
/// A pid is reused as soon as the process it named is gone, so the identity
/// is looked at as well: a zombie of somebody else is not our zombie.
#[cfg(unix)]
fn is_zombie(table: &Snapshot, target: &Target) -> bool {
    table
        .iter()
        .find(|proc| proc.pid == target.pid)
        .map(|proc| matches!(proc.state, Some('Z')) && same_process(proc, target))
        .unwrap_or(false)
}

/// Whether the process behind the target is the one we listed.
///
/// The start time tells two processes apart where the OS gives it. Elsewhere
/// the group and the command name are what we have to go by.
#[cfg(unix)]
fn same_process(proc: &Proc, target: &Target) -> bool {
    match (proc.start, target.start) {
        (Some(have), Some(wanted)) => have == wanted,
        _ => proc.pgid == target.pgid && proc.comm == target.comm,
    }
}

/// One process, as the OS tells it right now.
#[cfg(all(unix, test))]
fn process_by_pid(pid: u32) -> Option<Proc> {
    #[cfg(target_os = "linux")]
    {
        // /proc knows a single process exactly.
        if let Some(proc) = read_proc(pid) {
            return Some(proc);
        }
    }
    // Everywhere else (and when /proc has nothing) we ask `ps`.
    process_table().into_iter().find(|proc| proc.pid == pid)
}

/// The processes that belong to `root`: its descendants and the rest of its
/// process group.
///
/// The list is built twice over: the process tree (everything below the
/// child) and the call's own process group. The group is what makes the
/// list complete — a process that was orphaned when its parent died stays in
/// the group, and a process the tree does not know about yet (spawned while
/// the child was being given its grace period) is in it too.
///
/// The tree is walked only when the child is confirmed to be ours: the tree
/// is followed by the ppid of the child, and a pid that was handed to
/// somebody else would lead to a stranger's descendants. The group does not
/// need that proof — the child leads it, and the kernel keeps its number
/// reserved while the group lives.
///
/// The child itself is not in the list: the caller keeps it apart, because
/// the child's identity is what says that its pid is still ours to walk by.
///
/// Nothing outside that call is ever killed, so the browser daemon (a
/// long-lived process of its own) and other sessions' tabs stay alive. Two
/// things are dropped from the list even when they do show up inside the
/// tree: a browser process (Chrome is shared and must survive) and a daemon
/// that detached into a process group of its own (the browser daemon is
/// exactly that).
///
/// A dropped process takes its subtree with it: the helpers of the browser
/// daemon are the daemon's, not ours, and killing them would disturb the
/// shared browser just as much as killing the daemon itself.
#[cfg(unix)]
fn owned_processes(table: &Snapshot, root: u32, tree_is_ours: bool) -> Vec<Target> {
    let protected = protected_subtrees(table, root);

    let mut owned: Vec<Target> = Vec::new();
    let mut seen = vec![root];
    // The tree: everything below the child.
    if tree_is_ours {
        let mut frontier = vec![root];
        while let Some(parent) = frontier.pop() {
            for proc in table.iter() {
                if proc.ppid != parent || seen.contains(&proc.pid) {
                    continue;
                }
                seen.push(proc.pid);
                // A protected process is not ours to walk into either, because
                // everything below it belongs to it.
                if !(proc.pid != root && is_protected(proc)) {
                    frontier.push(proc.pid);
                }
                owned.push(Target::new(
                    proc.pid,
                    proc.pgid,
                    proc.comm.clone(),
                    proc.start,
                ));
            }
        }
    }
    // The group: whatever stayed in the call's own group, even after its
    // parent died.
    for proc in table.iter() {
        if proc.pgid == root && !seen.contains(&proc.pid) {
            seen.push(proc.pid);
            owned.push(Target::new(
                proc.pid,
                proc.pgid,
                proc.comm.clone(),
                proc.start,
            ));
        }
    }
    owned.retain(|target| !protected.contains(&target.pid));
    owned
}

/// The processes that must not be killed: a browser, a detached daemon, and
/// everything below them.
#[cfg(unix)]
fn protected_subtrees(table: &[Proc], root: u32) -> Vec<u32> {
    let mut protected = Vec::new();
    for proc in table {
        // The root is ours by definition, whatever it is called.
        if proc.pid == root || !is_protected(proc) {
            continue;
        }
        protected.push(proc.pid);
        let mut frontier = vec![proc.pid];
        while let Some(parent) = frontier.pop() {
            for child in table {
                if child.ppid == parent && !protected.contains(&child.pid) {
                    protected.push(child.pid);
                    frontier.push(child.pid);
                }
            }
        }
    }
    protected
}

/// A process we must never kill.
#[cfg(unix)]
fn is_protected(proc: &Proc) -> bool {
    if is_browser(&proc.comm) {
        return true;
    }
    // A descendant that leads a process group of its own is a daemon that
    // detached from us — the browser daemon is exactly that, and it is not
    // ours to kill.
    proc.pgid == proc.pid && proc.comm.contains("chrome-use")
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
#[derive(Clone, Debug, PartialEq)]
struct Proc {
    pid: u32,
    ppid: u32,
    pgid: u32,
    comm: String,
    /// The state letter: `R` (running), `S` (sleeping), `Z` (zombie)…
    state: Option<char>,
    /// When the process started, in clock ticks since boot. Linux knows this
    /// without asking anybody (`/proc`), the other unixes do not.
    start: Option<u64>,
}

/// A process we may have to signal.
///
/// The pid alone is not enough: it is reused as soon as the process it named
/// is gone, and a reused pid that is still signalled kills a stranger. The
/// start time tells two processes apart; where the OS does not give it, the
/// group and the command name are what we have.
#[derive(Debug)]
// Windows only ever names the pid; the rest of the identity is unix-only.
#[cfg_attr(windows, allow(dead_code))]
struct Target {
    pid: u32,
    pgid: u32,
    comm: String,
    start: Option<u64>,
    /// A handle to the exact process, where the kernel gives one (Linux).
    /// The signal goes through it, so it cannot land on a stranger.
    #[cfg(target_os = "linux")]
    pidfd: Option<pidfd::PidFd>,
}

impl Target {
    fn new(pid: u32, pgid: u32, comm: String, start: Option<u64>) -> Target {
        Target {
            pid,
            pgid,
            comm,
            start,
            #[cfg(target_os = "linux")]
            pidfd: None,
        }
    }
}

/// Every process on the machine, as far as we can see it.
#[cfg(target_os = "linux")]
fn process_table() -> Vec<Proc> {
    let (table, finished) = proc_table();
    if finished && !table.is_empty() {
        return table;
    }
    // The walk of /proc ran out of time: its listing is partial, and a
    // partial listing can leave processes of our own tree out of it. `ps`
    // has a deadline of its own and gives the whole table.
    let from_ps = parse_ps_output(&ps_output());
    if from_ps.is_empty() {
        table
    } else {
        from_ps
    }
}

/// Every process in /proc, and whether the walk got through in time.
///
/// The walk is given a deadline: /proc is read one entry at a time, and a
/// process that is stuck in a wait the kernel mirrors into /proc can hold a
/// read open for as long as it stays stuck. The walk therefore runs beside
/// the call, and the call goes on without it once the deadline is past.
#[cfg(target_os = "linux")]
fn proc_table() -> (Vec<Proc>, bool) {
    proc_table_within(PROC_LIMIT)
}

/// The walk of /proc, with a deadline of its own.
///
/// What the walk has collected by the deadline is what we go by; whether it
/// got through says whether the listing is the whole table or only a part of
/// it.
///
/// There is one walk at a time: a walk that gets stuck must not be able to
/// pile up threads behind it. A call that finds a walk in progress does not
/// start another one — it goes by what that walk has collected so far, and
/// asks `ps` for the whole table.
#[cfg(target_os = "linux")]
fn proc_table_within(limit: Duration) -> (Vec<Proc>, bool) {
    let started = WALKING
        .compare_exchange(false, true, Ordering::SeqCst, Ordering::SeqCst)
        .is_ok();
    if started {
        // The entries of the walk that is about to start.
        walk_entries().clear();
        let spawned = std::thread::Builder::new()
            .name("chatgpt-use-proc-walk".to_string())
            .spawn(|| {
                walk_proc();
                WALKING.store(false, Ordering::SeqCst);
            });
        if spawned.is_err() {
            // The walk could not even be started: there is no listing.
            WALKING.store(false, Ordering::SeqCst);
            return (Vec::new(), false);
        }
        // The walk is waited for, but not for ever.
        let deadline = Instant::now() + limit;
        while WALKING.load(Ordering::SeqCst) && Instant::now() < deadline {
            std::thread::sleep(POLL);
        }
    }
    let finished = !WALKING.load(Ordering::SeqCst);
    (walk_entries().clone(), finished)
}

/// The entries the walk of /proc collects.
#[cfg(target_os = "linux")]
fn walk_entries() -> std::sync::MutexGuard<'static, Vec<Proc>> {
    WALK.lock().unwrap_or_else(|poisoned| poisoned.into_inner())
}

/// The entries of the walk of /proc that is in progress.
#[cfg(target_os = "linux")]
static WALK: Mutex<Vec<Proc>> = Mutex::new(Vec::new());

/// Whether a walk of /proc is in progress.
#[cfg(target_os = "linux")]
static WALKING: AtomicBool = AtomicBool::new(false);

/// The walk of /proc itself.
///
/// The entries are collected as they are read, so that a walk that runs out
/// of time still hands over what it has.
#[cfg(target_os = "linux")]
fn walk_proc() {
    let Ok(entries) = std::fs::read_dir("/proc") else {
        return;
    };
    for entry in entries.flatten() {
        let name = entry.file_name();
        let Some(pid) = name.to_str().and_then(|n| n.parse::<u32>().ok()) else {
            continue;
        };
        if let Some(proc) = read_proc(pid) {
            walk_entries().push(proc);
        }
    }
}

/// How long the cleanup path may spend walking /proc.
#[cfg(target_os = "linux")]
const PROC_LIMIT: Duration = Duration::from_secs(1);

/// The output of `ps -eo pid=,ppid=,pgid=,stat=,comm=`.
///
/// The cleanup path must not hang: a `ps` that never answers would keep the
/// call from ever reaching SIGKILL. So the command runs under a deadline of
/// its own and is killed when it misses it.
#[cfg(unix)]
fn ps_output() -> String {
    let mut cmd = Command::new("ps");
    cmd.args(["-eo", "pid=,ppid=,pgid=,stat=,comm="]);
    bounded_output(&mut cmd, PS_LIMIT)
}

/// How long the cleanup path waits for `ps`.
#[cfg(unix)]
const PS_LIMIT: Duration = Duration::from_secs(1);

/// Run a command with a deadline and give back what it wrote.
///
/// The output goes to a file, not a pipe: a pipe fills up and the command
/// waits for a reader that is not there yet.
#[cfg(unix)]
fn bounded_output(cmd: &mut Command, limit: Duration) -> String {
    let Ok(capture) = Capture::attach(cmd) else {
        return String::new();
    };
    let Ok(mut child) = cmd.spawn() else {
        return String::new();
    };
    let deadline = Instant::now() + limit;
    loop {
        match child.try_wait() {
            Ok(Some(_)) => break,
            Ok(None) => {}
            Err(_) => break,
        }
        if Instant::now() >= deadline {
            let _ = child.kill();
            // The reap is bounded too: a command that survives the kill
            // must not turn the deadline of the call into a hang.
            let _ = wait_bounded(&mut child);
            break;
        }
        std::thread::sleep(POLL);
    }
    capture.read().0
}

/// `/proc/<pid>/stat`: the command name, the parent, the process group, the
/// state and the start time.
#[cfg(target_os = "linux")]
fn read_proc(pid: u32) -> Option<Proc> {
    let text = std::fs::read_to_string(format!("/proc/{pid}/stat")).ok()?;
    // The command name is parenthesised and may contain spaces and parens,
    // so the fields after it start after the LAST ')'.
    let close = text.rfind(')')?;
    let open = text.find('(')?;
    let comm = text[open + 1..close].to_string();
    let fields: Vec<&str> = text[close + 1..].split_whitespace().collect();
    // fields: state, ppid, pgrp, session, tty_nr, tpgid, flags, minflt,
    // cminflt, majflt, cmajflt, utime, stime, cutime, cstime, priority,
    // nice, num_threads, itrealvalue, starttime, ...
    let state = fields.first()?.chars().next();
    let ppid = fields.get(1)?.parse().ok()?;
    let pgid = fields.get(2)?.parse().ok()?;
    let start = fields.get(19)?.parse().ok()?;
    Some(Proc {
        pid,
        ppid,
        pgid,
        comm,
        state,
        start: Some(start),
    })
}

/// No /proc on this unix: ask `ps` instead.
#[cfg(all(unix, not(target_os = "linux")))]
fn process_table() -> Vec<Proc> {
    parse_ps_output(&ps_output())
}

/// The processes of `ps -eo pid=,ppid=,pgid=,stat=,comm=`.
///
/// `ps` aligns its columns with spaces, so the fields are separated by runs
/// of whitespace; the command name is the rest of the line and may contain
/// spaces of its own.
#[cfg(unix)]
fn parse_ps_output(text: &str) -> Vec<Proc> {
    let mut table = Vec::new();
    for line in text.lines() {
        // Collapse the alignment spaces, but keep the spaces inside the
        // command name.
        let collapsed = line.split_whitespace().collect::<Vec<_>>().join(" ");
        let mut parts = collapsed.splitn(5, ' ');
        let (Some(pid), Some(ppid), Some(pgid), Some(stat)) =
            (parts.next(), parts.next(), parts.next(), parts.next())
        else {
            continue;
        };
        let (Ok(pid), Ok(ppid), Ok(pgid)) =
            (pid.parse::<u32>(), ppid.parse::<u32>(), pgid.parse::<u32>())
        else {
            continue;
        };
        table.push(Proc {
            pid,
            ppid,
            pgid,
            comm: parts.next().unwrap_or("").trim().to_string(),
            state: stat.chars().next(),
            // `ps` does not tell us when the process started, so a recycled
            // pid can only be recognised by its group and its name.
            start: None,
        });
    }
    table
}

/// Whether a process is still there.
///
/// A zombie is not: it is over, only waiting to be reaped, and the entry in
/// /proc outlives the process for a moment.
#[cfg(all(unix, test))]
fn alive(pid: u32) -> bool {
    match process_by_pid(pid) {
        Some(proc) => !matches!(proc.state, Some('Z')),
        None => false,
    }
}

/// Ask a process to stop.
///
/// The signal goes through the handle to the exact process where the kernel
/// gives one: a pid is a name that gets reused, and a reused pid that is
/// still signalled kills a stranger. Without a handle the identity is looked
/// at first, and then the pid is signalled.
///
/// The kernel does the signalling: no `kill` program is started, so nothing
/// here can wait for a program to come and go.
#[cfg(unix)]
fn signal_term(table: &Snapshot, target: &Target) {
    signal(table, target, libc::SIGTERM);
}

/// Stop a process that did not.
#[cfg(unix)]
fn signal_kill(table: &Snapshot, target: &Target) {
    signal(table, target, libc::SIGKILL);
}

/// Send a signal to the target.
///
/// The handle is where the signal goes, wherever the kernel gives one: it
/// refers to the exact process, so the signal cannot land on a stranger even
/// if the pid was handed to somebody else in the meantime.
///
/// Without a handle the identity is looked at first, and a pid whose
/// identity cannot be confirmed is not signalled at all: a stranger that
/// happens to hold the number is not ours to kill.
#[cfg(unix)]
fn signal(table: &Snapshot, target: &Target, sig: libc::c_int) {
    #[cfg(target_os = "linux")]
    {
        if let Some(handle) = &target.pidfd {
            match handle.signal(sig) {
                Ok(()) => return,
                // The process is gone: there is nobody left to ask.
                Err(e) if e.raw_os_error() == Some(libc::ESRCH) => return,
                // The handle did not take the signal: the pid is used
                // instead, which is weaker, and that is worth saying.
                Err(e) => warn_by_pid(&format!(
                    "the handle of a process of this call did not take the signal ({e}); \
                     it is signalled by pid, after its identity was checked"
                )),
            }
        }
    }
    match identity_matches(table, target) {
        Some(true) => {}
        // The pid names another process now, or nothing at all: either way
        // there is nobody of ours to signal.
        Some(false) => return,
        // The identity could not be confirmed. A pid that may belong to a
        // stranger is not ours to signal, so the signal is not sent — but
        // that is worth saying out loud rather than passing for a clean
        // sweep.
        None => {
            warn_by_pid(&format!(
                "the identity of process {} of this call could not be confirmed; \
                 it is not signalled, so it may have outlived the call",
                target.pid
            ));
            return;
        }
    }
    let rc = unsafe { libc::kill(target.pid as libc::c_int, sig) };
    if rc != 0 {
        let error = std::io::Error::last_os_error();
        // The process ended between the check and the signal: that is the
        // outcome the signal was after anyway.
        if error.raw_os_error() != Some(libc::ESRCH) {
            warn_by_pid(&format!(
                "a signal to a process of this call did not get through ({error})"
            ));
        }
    }
}

/// Windows has no signals: ask for the process to stop.
///
/// Only the process we started is addressed — never its whole tree. Windows
/// cannot give us the tree without a dependency the project does not have,
/// and a whole-tree kill would take the shared browser with it: a browser
/// that happens to be a descendant of our call is still not ours to kill.
/// The price is that the call's own helpers may survive the timeout.
///
/// The helper runs under a deadline of its own: a `taskkill` that never
/// answers must not hold the cleanup hostage.
#[cfg(windows)]
fn signal_term(_table: &Snapshot, target: &Target) {
    run_bounded(
        "taskkill.exe",
        &["/PID", &target.pid.to_string()],
        TASKKILL_LIMIT,
    );
}

/// Stop a process that did not.
#[cfg(windows)]
fn signal_kill(_table: &Snapshot, target: &Target) {
    run_bounded(
        "taskkill.exe",
        &["/PID", &target.pid.to_string(), "/F"],
        TASKKILL_LIMIT,
    );
}

/// How long a helper program may take before it is given up on.
#[cfg(windows)]
const TASKKILL_LIMIT: Duration = Duration::from_secs(1);

/// Run a helper program with a deadline.
///
/// The wait for the helper is bounded, and a helper that misses the deadline
/// is killed and reaped with a bound of its own: a cleanup that cannot
/// finish must not become the hang it was meant to prevent.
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

/// Windows can only address the process we started, and the caller keeps it
/// apart: there is no tree to walk and no group to look at.
#[cfg(windows)]
fn owned_processes(_table: &Snapshot, _root: u32, _tree_is_ours: bool) -> Vec<Target> {
    Vec::new()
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

    /// A child that ignores SIGTERM keeps spawning while it is being given
    /// its grace period: the processes it spawns in the meantime are as much
    /// ours as the ones it had already spawned, and must not be left behind.
    #[test]
    fn a_child_that_keeps_spawning_leaves_nothing_behind() {
        let dir = temp_dir("spawning");
        let pid_file = dir.join("spawned.pid");
        let script = format!(
            "trap '' TERM; while :; do sleep 30 & echo $! >> {pid_file}; sleep 0.05; done",
            pid_file = pid_file.display()
        );
        let mut cmd = sh(&script);
        let error = run(&mut cmd, Duration::from_millis(300), &|| false).unwrap_err();
        assert!(matches!(error, RunError::Timeout { .. }), "{error:?}");

        let pids: Vec<u32> = std::fs::read_to_string(&pid_file)
            .unwrap_or_default()
            .lines()
            .filter_map(|line| line.trim().parse().ok())
            .collect();
        assert!(!pids.is_empty(), "the child spawned nothing");
        for pid in pids {
            assert!(!alive(pid), "a helper ({pid}) of the call is still running");
        }
        std::fs::remove_dir_all(&dir).unwrap();
    }

    /// The processes of THIS call go; the browser and the browser daemon do
    /// not — even when they show up inside the call's own tree.
    #[test]
    fn helpers_are_killed_and_a_browser_is_not() {
        let dir = temp_dir("browser");
        let browser = dir.join("chromium");
        std::fs::copy("/bin/sleep", &browser).unwrap();
        // The daemon: a shell under the name the CLI has, detached into a
        // process group of its own. It spawns a helper of its own, which
        // belongs to the daemon just as much as the daemon does.
        let daemon = dir.join("chrome-use");
        std::fs::copy("/bin/sh", &daemon).unwrap();
        for path in [&browser, &daemon] {
            let mut perms = std::fs::metadata(path).unwrap().permissions();
            std::os::unix::fs::PermissionsExt::set_mode(&mut perms, 0o755);
            std::fs::set_permissions(path, perms).unwrap();
        }
        let helper_pid_file = dir.join("helper.pid");
        let browser_pid_file = dir.join("browser.pid");
        let daemon_pid_file = dir.join("daemon.pid");
        let daemon_helper_pid_file = dir.join("daemon-helper.pid");
        let script = format!(
            "sleep 30 & echo $! > {helper}; \
             {browser} 30 & echo $! > {browser_pid}; \
             setsid {daemon} -c 'echo $$ > {daemon_pid}; sleep 30 & echo $! > {daemon_helper}; wait' & \
             sleep 30",
            helper = helper_pid_file.display(),
            browser = browser.display(),
            browser_pid = browser_pid_file.display(),
            daemon = daemon.display(),
            daemon_pid = daemon_pid_file.display(),
            daemon_helper = daemon_helper_pid_file.display(),
        );

        let mut cmd = sh(&script);
        // Wait for the script to have spawned everything it promises before the
        // run is cut short: a deadline that expires while the machine is busy
        // would leave a helper out of the kill list, and the test would then
        // prove nothing about the browser.
        let spawned = || {
            helper_pid_file.exists()
                && browser_pid_file.exists()
                && daemon_pid_file.exists()
                && daemon_helper_pid_file.exists()
        };
        let error = run(&mut cmd, Duration::from_secs(15), &spawned).unwrap_err();
        assert!(matches!(error, RunError::Cancelled { .. }), "{error:?}");

        let helper: u32 = read_pid(&helper_pid_file);
        let browser_pid: u32 = read_pid(&browser_pid_file);
        let daemon_pid: u32 = read_pid(&daemon_pid_file);
        let daemon_helper: u32 = read_pid(&daemon_helper_pid_file);
        assert!(!alive(helper), "a helper of this call is still running");
        assert!(alive(browser_pid), "the browser must not be killed");
        assert!(alive(daemon_pid), "the browser daemon must not be killed");
        assert!(
            alive(daemon_helper),
            "a helper of the browser daemon must not be killed either"
        );

        for pid in [browser_pid, daemon_pid, daemon_helper] {
            let _ = Command::new("kill")
                .args(["-KILL", &pid.to_string()])
                .status();
        }
        std::fs::remove_dir_all(&dir).unwrap();
    }

    /// The helpers of a call get their grace period even when the child they
    /// belong to is already gone: the child leaving first must not take the
    /// time the helpers need away from them.
    #[test]
    fn a_helper_is_given_its_grace_when_the_child_is_already_gone() {
        let dir = temp_dir("grace");
        let pid_file = dir.join("helper.pid");
        // The child ignores SIGTERM and dies of it; the helper ignores it as
        // well and has to be stopped by SIGKILL — after its grace period.
        let script = format!(
            "sh -c 'trap \"\" TERM; sleep 30' & echo $! > {pid_file}; sleep 30",
            pid_file = pid_file.display()
        );
        let mut cmd = sh(&script);
        let started = Instant::now();
        let spawned = || pid_file.exists();
        let error = run(&mut cmd, Duration::from_secs(15), &spawned).unwrap_err();
        assert!(matches!(error, RunError::Cancelled { .. }), "{error:?}");
        assert!(
            started.elapsed() >= TERM_GRACE,
            "the helper was stopped without the grace period it was owed"
        );
        let helper = read_pid(&pid_file);
        assert!(!alive(helper), "the helper is still running");
        std::fs::remove_dir_all(&dir).unwrap();
    }

    /// A listing that failed shows no child at all: that is not evidence that
    /// the child ended, and a child that is alive must not be taken for one
    /// that is gone — it would outlive the cleanup.
    #[test]
    fn a_child_the_listing_did_not_show_is_not_taken_for_one_that_ended() {
        let mut child = Command::new("sleep")
            .arg("30")
            .spawn()
            .expect("sleep is there");
        let empty: Snapshot = Vec::new();
        let pid = child.id();
        assert!(
            !child_is_gone(&mut child, &empty, pid, None),
            "an empty listing says nothing about the child"
        );
        let _ = child.kill();
        let _ = child.wait();
    }

    /// The kernel is asked about a pid directly, and its answer does not
    /// depend on any listing: "no such process" is the only proof of death.
    #[test]
    fn the_kernel_proves_whether_a_process_is_gone() {
        let mut child = Command::new("sleep")
            .arg("30")
            .spawn()
            .expect("sleep is there");
        let pid = child.id();
        assert_eq!(pid_exists(pid), Some(true), "the process is running");
        let _ = child.kill();
        let _ = child.wait();
        assert_eq!(pid_exists(pid), Some(false), "the kernel says it is gone");
    }

    /// A helper the listing did not show is not taken for one that ended:
    /// the kernel is asked, and only its answer counts.
    #[test]
    fn a_process_the_listing_did_not_show_is_asked_about() {
        let mut child = Command::new("sleep")
            .arg("30")
            .spawn()
            .expect("sleep is there");
        let pid = child.id();
        let empty: Snapshot = Vec::new();
        let target = Target::new(pid, pid, "sleep".to_string(), None);
        assert_eq!(
            target_life(&empty, &target),
            Life::Alive,
            "the kernel says it is running"
        );
        let _ = child.kill();
        let _ = child.wait();
        assert_eq!(
            target_life(&empty, &target),
            Life::Gone,
            "the kernel says it is gone"
        );
    }

    /// A helper whose state nobody can vouch for is still stopped: the
    /// signal goes through the handle to the exact process, so an unknown
    /// state is not a reason to leave it running.
    #[cfg(target_os = "linux")]
    #[test]
    fn a_helper_the_listing_did_not_show_is_still_stopped() {
        let mut child = Command::new("sleep")
            .arg("30")
            .spawn()
            .expect("sleep is there");
        let pid = child.id();
        let table = snapshot();
        let proc = table
            .iter()
            .find(|proc| proc.pid == pid)
            .expect("the helper is in the table");
        let mut target = Target::new(pid, proc.pgid, proc.comm.clone(), proc.start);
        attach(&mut target);
        let empty: Snapshot = Vec::new();
        signal_kill(&empty, &target);
        let _ = child.wait();
        assert!(!alive(pid), "the helper is still running");
    }

    /// The child is stopped through the handle to the exact process: a pid
    /// that was handed to somebody else cannot be hit by it.
    #[cfg(target_os = "linux")]
    #[test]
    fn the_child_is_stopped_through_its_handle() {
        let mut child = Command::new("sleep")
            .arg("30")
            .spawn()
            .expect("sleep is there");
        let pid = child.id();
        let table = snapshot();
        let proc = table
            .iter()
            .find(|proc| proc.pid == pid)
            .expect("the child is in the table");
        let mut root = Target::new(pid, proc.pgid, proc.comm.clone(), proc.start);
        attach(&mut root);
        kill_root(&mut child, Some(&root), &table);
        let _ = child.wait();
        assert!(!alive(pid), "the child is still running");
    }

    /// A child that was reaped without ever becoming a zombie — the parent
    /// ignored SIGCHLD — is over all the same: the kernel says so, and a
    /// listing that does not show it is no proof of anything.
    #[cfg(target_os = "linux")]
    #[test]
    fn a_child_the_kernel_says_is_gone_is_over() {
        let mut child = Command::new("sleep")
            .arg("30")
            .spawn()
            .expect("sleep is there");
        let pid = child.id();
        let table = snapshot();
        let proc = table
            .iter()
            .find(|proc| proc.pid == pid)
            .expect("the child is in the table");
        let mut root = Target::new(pid, proc.pgid, proc.comm.clone(), proc.start);
        attach(&mut root);
        let _ = child.kill();
        let _ = child.wait();
        let empty: Snapshot = Vec::new();
        assert!(
            child_is_gone(&mut child, &empty, pid, Some(&root)),
            "the kernel says the child is gone"
        );
    }

    /// A tree of a pid that is gone is not ours to walk: the kernel says the
    /// child is over, and the number it had may belong to somebody else now.
    #[cfg(target_os = "linux")]
    #[test]
    fn a_tree_of_a_child_that_is_gone_is_not_walked() {
        let mut child = Command::new("sleep")
            .arg("30")
            .spawn()
            .expect("sleep is there");
        let pid = child.id();
        let table = snapshot();
        let proc = table
            .iter()
            .find(|proc| proc.pid == pid)
            .expect("the child is in the table");
        let mut root = Target::new(pid, proc.pgid, proc.comm.clone(), proc.start);
        attach(&mut root);
        assert!(
            root_is_ours(&table, Some(&root)),
            "the tree of our own child is ours"
        );

        let _ = child.kill();
        let _ = child.wait();
        assert!(
            !root_is_ours(&table, Some(&root)),
            "the tree of a child that is gone is not ours to walk"
        );
    }

    /// The walk of /proc is given a deadline: the call goes on without it
    /// rather than waiting for a read that never ends.
    #[cfg(target_os = "linux")]
    #[test]
    fn the_walk_of_proc_does_not_outlast_its_deadline() {
        let started = Instant::now();
        let (_table, _finished) = proc_table_within(Duration::from_millis(0));
        assert!(
            started.elapsed() < Duration::from_secs(1),
            "the walk of /proc was not bounded"
        );
    }

    /// A walk that got through gives the whole table — our own process among
    /// it, so that the tree of the call can be built from it.
    #[cfg(target_os = "linux")]
    #[test]
    fn the_walk_of_proc_gives_the_whole_table() {
        let (table, finished) = whole_proc_table();
        assert!(finished, "the walk of /proc did not get through in time");
        assert!(
            table.iter().any(|proc| proc.pid == std::process::id()),
            "this process is not in the table"
        );
    }

    /// The table of /proc, waited for: another walk may be in progress, and
    /// the call then goes by what that walk has collected.
    #[cfg(target_os = "linux")]
    fn whole_proc_table() -> (Vec<Proc>, bool) {
        for _ in 0..50 {
            let (table, finished) = proc_table();
            if finished {
                return (table, finished);
            }
            std::thread::sleep(Duration::from_millis(20));
        }
        proc_table()
    }

    /// The tree of a pid that is not ours is not walked: the group is ours,
    /// but the tree is followed by the ppid of the child, and a pid that was
    /// handed to somebody else would lead to a stranger's descendants.
    #[test]
    fn the_tree_of_a_pid_that_is_not_ours_is_not_walked() {
        let dir = temp_dir("tree");
        let pid_file = dir.join("helper.pid");
        // The helper leaves the group of the child, so only the tree reaches
        // it.
        let script = format!(
            "setsid sleep 30 & echo $! > {pid_file}; wait",
            pid_file = pid_file.display()
        );
        let mut child = sh(&script).spawn().expect("sh is there");
        let mut helper = 0;
        for _ in 0..200 {
            if pid_file.exists() {
                helper = read_pid(&pid_file);
                break;
            }
            std::thread::sleep(Duration::from_millis(20));
        }
        assert!(helper > 0, "the helper was not spawned");

        let table = snapshot();
        let ours = owned_processes(&table, child.id(), true);
        let theirs = owned_processes(&table, child.id(), false);
        assert!(
            ours.iter().any(|target| target.pid == helper),
            "the tree of our own child is not walked"
        );
        assert!(
            !theirs.iter().any(|target| target.pid == helper),
            "the tree of a pid that is not ours is walked"
        );

        let _ = child.kill();
        let _ = child.wait();
        let _ = Command::new("kill")
            .args(["-KILL", &helper.to_string()])
            .status();
        std::fs::remove_dir_all(&dir).unwrap();
    }

    /// A process the `ps` fallback gave us — a listing without a start time —
    /// still gets a handle: the group and the name are checked against /proc,
    /// and the start time is taken from there.
    #[cfg(target_os = "linux")]
    #[test]
    fn a_process_without_a_start_time_still_gets_a_handle() {
        let mut child = Command::new("sleep")
            .arg("30")
            .spawn()
            .expect("sleep is there");
        let pid = child.id();
        let proc = read_proc(pid).expect("the child is in /proc");
        // The listing that the `ps` fallback gives: no start time.
        let mut target = Target::new(pid, proc.pgid, proc.comm.clone(), None);
        attach(&mut target);
        assert!(
            target.pidfd.is_some(),
            "no handle for a process of the listing"
        );
        assert!(
            target.start.is_some(),
            "the start time was not taken from /proc"
        );
        let _ = child.kill();
        let _ = child.wait();
    }

    /// A pid that was recycled belongs to somebody else: the start time tells
    /// the two apart, and the stranger must not be signalled.
    #[test]
    fn a_recycled_pid_is_not_the_process_we_listed() {
        let table = snapshot();
        let me = table
            .iter()
            .find(|proc| proc.pid == std::process::id())
            .expect("this process is in the table");
        let Some(start) = me.start else {
            // The OS does not tell us when a process started, so the pid
            // cannot be told apart from a recycled one here.
            return;
        };
        let target = Target::new(me.pid, me.pgid, me.comm.clone(), Some(start));
        assert_eq!(
            identity_matches(&table, &target),
            Some(true),
            "the process is the one we listed"
        );

        // Same process, same name, same group — only the start time tells
        // that the pid was recycled and somebody else holds it now.
        let stranger = Target::new(
            me.pid,
            me.pgid,
            me.comm.clone(),
            Some(start.wrapping_add(1)),
        );
        assert_eq!(
            identity_matches(&table, &stranger),
            Some(false),
            "a pid that was recycled must not be signalled"
        );
    }

    /// The signal goes through a handle to the exact process where the
    /// kernel gives one — and the handle is only given to the process we
    /// listed.
    #[cfg(target_os = "linux")]
    #[test]
    fn a_handle_is_only_given_to_the_process_we_listed() {
        let table = snapshot();
        let me = table
            .iter()
            .find(|proc| proc.pid == std::process::id())
            .expect("this process is in the table");
        let Some(start) = me.start else {
            return;
        };
        let mut ours = Target::new(me.pid, me.pgid, me.comm.clone(), Some(start));
        attach(&mut ours);
        assert!(ours.pidfd.is_some(), "no handle to the process we listed");

        // Same pid, same name, same group — only the start time tells that
        // the pid was recycled and somebody else holds it now.
        let mut stranger = Target::new(
            me.pid,
            me.pgid,
            me.comm.clone(),
            Some(start.wrapping_add(1)),
        );
        attach(&mut stranger);
        assert!(stranger.pidfd.is_none(), "a stranger got a handle");
    }

    /// The output of `ps` is aligned with spaces, and the command name may
    /// contain spaces of its own.
    #[test]
    fn the_ps_parser_reads_aligned_columns() {
        let table = parse_ps_output(
            "  1234     1  1234 S chrome-use\n  2345  1234  1234 S Google Chrome Helper\n",
        );
        assert_eq!(
            table,
            vec![
                Proc {
                    pid: 1234,
                    ppid: 1,
                    pgid: 1234,
                    comm: "chrome-use".to_string(),
                    state: Some('S'),
                    start: None,
                },
                Proc {
                    pid: 2345,
                    ppid: 1234,
                    pgid: 1234,
                    comm: "Google Chrome Helper".to_string(),
                    state: Some('S'),
                    start: None,
                },
            ]
        );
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
