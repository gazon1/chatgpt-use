//! A pidfd: a handle to one exact process.
//!
//! A pid is a name that gets reused: the process it named is gone, the next
//! process may get the same number, and a signal sent by that number then
//! hits a stranger. A pidfd is a descriptor that refers to the process it was
//! opened for and keeps referring to it until it is closed — the kernel does
//! not hand the identity behind it to anybody else.
//!
//! The kernel offers two calls, `pidfd_open` and `pidfd_send_signal`. `nix`
//! has no wrappers for them (as of 0.31), so they are made through the raw
//! syscall interface of `libc`, which `nix` re-exports. The kernel knows
//! pidfds since 5.3; where it does not, `open` fails and the caller falls
//! back to signalling by pid.

use std::io;

use nix::libc::{c_int, c_long, c_uint, c_void};

/// A handle to one process.
#[derive(Debug)]
pub struct PidFd {
    fd: i32,
}

impl PidFd {
    /// Open a handle to the process with this pid.
    ///
    /// Fails when the process is gone (`ESRCH`) and when the kernel is too
    /// old for pidfds (`ENOSYS`).
    pub fn open(pid: u32) -> io::Result<PidFd> {
        let fd = unsafe {
            nix::libc::syscall(
                nix::libc::SYS_pidfd_open as c_long,
                pid as c_uint,
                0 as c_uint,
            )
        };
        if fd < 0 {
            return Err(io::Error::last_os_error());
        }
        Ok(PidFd { fd: fd as i32 })
    }

    /// Send a signal to the process this handle refers to.
    ///
    /// The signal goes to the process the handle was opened for, whatever
    /// its pid says now.
    pub fn signal(&self, signal: c_int) -> io::Result<()> {
        let rc = unsafe {
            nix::libc::syscall(
                nix::libc::SYS_pidfd_send_signal as c_long,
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
        !matches!(
            self.signal(0),
            Err(e) if e.raw_os_error() == Some(nix::libc::ESRCH)
        )
    }
}

impl Drop for PidFd {
    fn drop(&mut self) {
        unsafe {
            nix::libc::close(self.fd);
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
            .signal(nix::libc::SIGKILL)
            .expect("the signal gets through");
        let status = child.wait().expect("the child is reaped");
        assert!(!status.success(), "the process died");
        assert!(
            !handle.is_alive(),
            "the handle still refers to a process that is gone"
        );
    }

    /// A pid that is not there has no handle.
    #[test]
    fn a_pid_that_is_gone_has_no_handle() {
        assert!(PidFd::open(u32::MAX).is_err(), "a handle to nothing");
    }
}
