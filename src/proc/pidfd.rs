//! A pidfd: a handle to one exact process.
//!
//! A pid is a name that gets reused: the process it named is gone, the next
//! process may get the same number, and a signal sent by that number then
//! hits a stranger. A pidfd is a descriptor that refers to the process it was
//! opened for and keeps referring to it until it is closed — the kernel does
//! not hand the identity behind it to anybody else.
//!
//! The kernel offers two calls, `pidfd_open` and `pidfd_send_signal`. They are
//! made through the raw syscall interface of `libc`: the kernel knows pidfds
//! since 5.3; where it does not, `open` fails with `ENOSYS` and the caller
//! falls back to signalling by pid.

use std::io;

use libc::{c_int, c_long, c_uint, c_void};

/// Why a handle could not be opened.
///
/// The three cases are told apart, because they call for different answers: a
/// kernel that is too old is nothing to report, a process that is gone has
/// nobody left to signal, and any other failure means the signal will travel
/// by pid — a weaker guarantee, which the caller has to know about.
#[derive(Debug)]
pub enum Open {
    /// The kernel does not know pidfds.
    Unsupported,
    /// The process is gone.
    Gone,
    /// The handle could not be taken for any other reason.
    Failed(io::Error),
}

impl Open {
    /// Whether the kernel is simply too old for pidfds.
    pub fn is_unsupported(&self) -> bool {
        matches!(self, Open::Unsupported)
    }

    /// Whether the process is simply gone.
    pub fn is_gone(&self) -> bool {
        matches!(self, Open::Gone)
    }
}

impl std::fmt::Display for Open {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            Open::Unsupported => write!(f, "the kernel does not know pidfds"),
            Open::Gone => write!(f, "the process is gone"),
            Open::Failed(e) => write!(f, "{e}"),
        }
    }
}

/// What an error from the kernel means.
fn classify(errno: i32) -> Open {
    match errno {
        libc::ENOSYS => Open::Unsupported,
        libc::ESRCH => Open::Gone,
        _ => Open::Failed(io::Error::from_raw_os_error(errno)),
    }
}

/// A handle to one process.
#[derive(Debug)]
pub struct PidFd {
    fd: i32,
}

impl PidFd {
    /// Open a handle to the process with this pid.
    ///
    /// Fails when the process is gone (`ESRCH`), when the kernel is too old
    /// for pidfds (`ENOSYS`), and for any other reason the kernel gives —
    /// a handle that cannot be taken is told apart from a kernel that has
    /// never heard of pidfds.
    pub fn open(pid: u32) -> Result<PidFd, Open> {
        let fd =
            unsafe { libc::syscall(libc::SYS_pidfd_open as c_long, pid as c_uint, 0 as c_uint) };
        if fd < 0 {
            let error = io::Error::last_os_error();
            let errno = error.raw_os_error().unwrap_or(libc::EIO);
            return Err(classify(errno));
        }
        Ok(PidFd { fd: fd as i32 })
    }

    /// Send a signal to the process this handle refers to.
    ///
    /// The signal goes to the process the handle was opened for, whatever
    /// its pid says now.
    pub fn signal(&self, signal: c_int) -> io::Result<()> {
        let rc = unsafe {
            libc::syscall(
                libc::SYS_pidfd_send_signal as c_long,
                self.fd as c_int,
                signal as c_int,
                std::ptr::null::<c_void>(),
                0 as c_uint,
            )
        };
        if rc < 0 {
            return Err(io::Error::last_os_error());
        }
        Ok(())
    }

    /// Whether the process is still there: signal 0 asks without sending.
    pub fn is_alive(&self) -> bool {
        !matches!(self.probe(), Some(false))
    }

    /// What the kernel says about the process.
    ///
    /// `Some(true)` — it is running. `Some(false)` — it is gone: the kernel
    /// says so, and that is the only answer that counts as proof. `None` —
    /// the kernel did not answer, and that is not evidence of anything.
    pub fn probe(&self) -> Option<bool> {
        match self.signal(0) {
            Ok(()) => Some(true),
            Err(e) if e.raw_os_error() == Some(libc::ESRCH) => Some(false),
            Err(_) => None,
        }
    }
}

impl Drop for PidFd {
    fn drop(&mut self) {
        unsafe {
            libc::close(self.fd);
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    /// The handle refers to the process, not to the number: the signal goes
    /// to the process it was opened for, and to nobody else.
    #[test]
    fn a_handle_signals_the_process_it_was_opened_for() {
        let mut child = std::process::Command::new("sleep")
            .arg("30")
            .spawn()
            .expect("sleep is there");
        let handle = PidFd::open(child.id()).expect("the kernel has pidfds");
        assert!(handle.is_alive(), "the process is running");

        handle
            .signal(libc::SIGKILL)
            .expect("the signal gets through");
        let status = child.wait().expect("the child is reaped");
        assert!(!status.success(), "the process died");
        assert!(
            !handle.is_alive(),
            "the handle still refers to a process that is gone"
        );
    }

    /// A pid that is not there has no handle — and that is not the same as a
    /// kernel that cannot give handles at all.
    #[test]
    fn a_pid_that_is_gone_has_no_handle() {
        let mut child = std::process::Command::new("true")
            .spawn()
            .expect("true is there");
        let pid = child.id();
        child.wait().expect("the child is over");
        let error = PidFd::open(pid).expect_err("a handle to nothing");
        assert!(error.is_gone(), "the process is gone");
        assert!(!error.is_unsupported(), "the kernel does know pidfds");
    }

    /// A kernel that is too old is told apart from a failure: the first one
    /// is expected and needs no report, the second one weakens the signal
    /// and does.
    #[test]
    fn a_kernel_without_pidfds_is_told_from_a_failure() {
        assert!(
            classify(libc::ENOSYS).is_unsupported(),
            "an old kernel is not a failure"
        );
        assert!(
            !classify(libc::EMFILE).is_unsupported(),
            "a failure is not an old kernel"
        );
        assert!(
            !classify(libc::EMFILE).is_gone(),
            "a failure is not a gone process"
        );
    }
}
