//! Exercise the real OS lock in separate processes without opening a browser.
//! Environment overrides belong only to the child, so parallel tests do not
//! race over HOME or touch the user's actual shared lock.

use super::*;
use std::process::{Child, Stdio};

struct Worker(Child);

impl Drop for Worker {
    fn drop(&mut self) {
        let _ = self.0.kill();
        let _ = self.0.wait();
    }
}

fn check_lock(home_source: &str) {
    let unique = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .unwrap()
        .as_nanos();
    let dir = std::env::temp_dir().join(format!(
        "chatgpt-use-lock-{}-{unique}-{home_source}",
        std::process::id()
    ));
    std::fs::create_dir_all(&dir).unwrap();
    let path = dir.join(".chatgpt-web.lock");
    let held = File::create(&path).unwrap();
    held.lock().unwrap();

    let mut command = Command::new(std::env::current_exe().unwrap());
    command
        .args([
            "--exact",
            "channel::lock_tests::lock_child",
            "--ignored",
            "--nocapture",
        ])
        .env("CGU_TEST_LOCK_DIR", &dir)
        .env_remove("HOME")
        .env_remove("USERPROFILE")
        .env_remove("HOMEDRIVE")
        .env_remove("HOMEPATH")
        .stdout(Stdio::null())
        .stderr(Stdio::inherit());
    match home_source {
        "home" => {
            command
                .env("HOME", &dir)
                .env("USERPROFILE", dir.join("different-profile"));
        }
        "profile" => {
            command.env("USERPROFILE", &dir);
        }
        "drive-path" => {
            let text = dir.to_str().unwrap();
            assert_eq!(&text[1..2], ":", "expected a drive-qualified temp path");
            command.env("HOMEDRIVE", &text[..2]);
            command.env("HOMEPATH", &text[2..]);
        }
        _ => unreachable!(),
    }
    let mut worker = Worker(command.spawn().unwrap());
    let deadline = Instant::now() + Duration::from_secs(15);
    while !dir.join("ready").exists() {
        assert!(
            worker.0.try_wait().unwrap().is_none(),
            "child failed before entering the wait test ({home_source})"
        );
        assert!(Instant::now() < deadline, "child did not become ready");
        std::thread::sleep(Duration::from_millis(20));
    }

    // The child has already verified busy-fail and is now attempting a normal
    // acquisition. It must not enter while this process still owns the lock.
    std::thread::sleep(Duration::from_millis(350));
    assert!(worker.0.try_wait().unwrap().is_none());
    assert!(!dir.join("acquired").exists());
    drop(held);

    let deadline = Instant::now() + Duration::from_secs(15);
    loop {
        if let Some(status) = worker.0.try_wait().unwrap() {
            assert!(status.success(), "lock child failed ({home_source})");
            break;
        }
        assert!(
            Instant::now() < deadline,
            "child did not acquire released lock"
        );
        std::thread::sleep(Duration::from_millis(20));
    }
    assert!(dir.join("acquired").exists());
    drop(worker);
    std::fs::remove_dir_all(&dir).unwrap();
}

#[test]
fn explicit_home_preserves_shared_lock_location() {
    check_lock("home");
}

#[test]
#[cfg(windows)]
fn missing_home_uses_userprofile_and_serializes_processes() {
    check_lock("profile");
}

#[test]
#[cfg(windows)]
fn missing_home_and_userprofile_use_drive_path() {
    check_lock("drive-path");
}

/// Invoked only by check_lock; never calls chrome-use or ChatGPT.
#[test]
#[ignore = "subprocess helper for the surface lock tests"]
fn lock_child() {
    let dir = PathBuf::from(std::env::var_os("CGU_TEST_LOCK_DIR").unwrap());
    assert_eq!(lock_path(), Some(dir.join(".chatgpt-web.lock")));
    let error = match SurfaceLock::acquire(true, Duration::from_secs(5)) {
        Ok(_) => panic!("busy-fail acquired a lock held by another process"),
        Err(error) => error,
    };
    let error = channel_error(&error).expect("expected a typed busy error");
    assert_eq!(error.kind, ErrorKind::Busy);
    assert_eq!(error.submitted, Submitted::No);
    std::fs::write(dir.join("ready"), "ready").unwrap();

    let lock = SurfaceLock::acquire(false, Duration::from_secs(30)).unwrap();
    assert!(lock._file.is_some(), "acquisition silently skipped locking");
    std::fs::write(dir.join("acquired"), "acquired").unwrap();
    drop(lock);
    // Closing a channel releases the lock for the next request.
    assert!(SurfaceLock::acquire(true, Duration::from_secs(5))
        .unwrap()
        ._file
        .is_some());
}

/// Invoked only by `the_lock_is_released_when_the_owner_is_killed`; takes the
/// lock and waits to be killed.
#[test]
#[ignore = "subprocess helper for the surface lock tests"]
fn lock_child_hold() {
    let dir = PathBuf::from(std::env::var_os("CGU_TEST_LOCK_DIR").unwrap());
    let lock = SurfaceLock::acquire(false, Duration::from_secs(30)).unwrap();
    assert!(lock._file.is_some(), "acquisition silently skipped locking");
    std::fs::write(dir.join("held"), "held").unwrap();
    // Hold it until the parent kills this process.
    loop {
        std::thread::sleep(Duration::from_millis(50));
    }
}

/// A temp lock file for the in-process lock tests.
fn temp_lock_path(tag: &str) -> PathBuf {
    let unique = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .unwrap()
        .as_nanos();
    let dir = std::env::temp_dir().join(format!(
        "chatgpt-use-lock-{}-{unique}-{tag}",
        std::process::id()
    ));
    std::fs::create_dir_all(&dir).unwrap();
    dir.join(".chatgpt-web.lock")
}

/// A waiter that runs out of time gives up with a Busy error, and leaves the
/// lock to its holder.
#[test]
fn a_waiter_gives_up_at_its_deadline() {
    let path = temp_lock_path("deadline");
    let held = File::create(&path).unwrap();
    held.lock().unwrap();

    let error = match SurfaceLock::acquire_at(Some(path.clone()), false, Duration::from_millis(300))
    {
        Ok(_) => panic!("the waiter took a lock that is held"),
        Err(error) => error,
    };
    let error = channel_error(&error).expect("expected a typed busy error");
    assert_eq!(error.kind, ErrorKind::Busy);
    assert_eq!(error.submitted, Submitted::No);

    // The holder still has it, and the lock file was not deleted behind its
    // back: the OS releases it when the descriptor closes.
    drop(held);
    // The release is not visible at once: a child forked while the lock was
    // held inherits a copy of the descriptor, and the lock belongs to that
    // copy too until the child execs away. Wait for the lock instead of
    // failing on the very first try.
    let lock = SurfaceLock::acquire_at(Some(path.clone()), false, Duration::from_secs(5)).unwrap();
    assert!(lock._file.is_some());
    assert!(path.exists(), "the lock file must not be removed by hand");
    drop(lock);
    std::fs::remove_file(&path).unwrap();
}

/// A cancelled waiter stops waiting at once and takes nothing.
#[test]
fn a_cancelled_waiter_leaves_the_lock_free() {
    let path = temp_lock_path("cancelled");
    let held = File::create(&path).unwrap();
    held.lock().unwrap();

    let flag = std::sync::Arc::new(std::sync::atomic::AtomicBool::new(true));
    let error = with_cancel_flag(flag, || {
        match SurfaceLock::acquire_at(Some(path.clone()), false, Duration::from_secs(30)) {
            Ok(_) => panic!("the cancelled waiter took a lock that is held"),
            Err(error) => error,
        }
    });
    let error = channel_error(&error).expect("expected a typed cancelled error");
    assert_eq!(error.kind, ErrorKind::Cancelled);

    // The queue is free again: the next request gets the lock.
    drop(held);
    // As above: the copy of the descriptor a forked child may still hold
    // delays the release a little, so wait for the lock instead of failing
    // on the first try.
    let lock = SurfaceLock::acquire_at(Some(path.clone()), false, Duration::from_secs(5)).unwrap();
    assert!(lock._file.is_some());
    drop(lock);
    std::fs::remove_file(&path).unwrap();
}

/// The lock is released by the OS when the owner dies, however it dies.
#[test]
fn the_lock_is_released_when_the_owner_is_killed() {
    let dir = std::env::temp_dir().join(format!(
        "chatgpt-use-lock-kill-{}-{}",
        std::process::id(),
        std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .unwrap()
            .as_nanos()
    ));
    std::fs::create_dir_all(&dir).unwrap();
    let path = dir.join(".chatgpt-web.lock");

    let mut command = Command::new(std::env::current_exe().unwrap());
    command
        .args([
            "--exact",
            "channel::lock_tests::lock_child_hold",
            "--ignored",
            "--nocapture",
        ])
        .env("CGU_TEST_LOCK_DIR", &dir)
        .env_remove("HOME")
        .env_remove("USERPROFILE")
        .env_remove("HOMEDRIVE")
        .env_remove("HOMEPATH")
        .env("HOME", &dir)
        .env("USERPROFILE", &dir)
        .stdout(Stdio::null())
        .stderr(Stdio::inherit());
    let mut worker = Worker(command.spawn().unwrap());
    let deadline = Instant::now() + Duration::from_secs(15);
    while !dir.join("held").exists() {
        assert!(
            worker.0.try_wait().unwrap().is_none(),
            "child failed before holding the lock"
        );
        assert!(Instant::now() < deadline, "child did not take the lock");
        std::thread::sleep(Duration::from_millis(20));
    }

    // Force-kill the owner: no cleanup, no unlock, just the process gone.
    let killed = Command::new("kill")
        .args(["-KILL", &worker.0.id().to_string()])
        .status()
        .map(|s| s.success())
        .unwrap_or(false);
    assert!(killed, "could not force-kill the lock owner");
    let _ = worker.0.wait();

    // The OS released the lock with the dead process's descriptor.
    let lock = SurfaceLock::acquire_at(Some(path.clone()), true, Duration::from_secs(5)).unwrap();
    assert!(lock._file.is_some(), "the lock was not released by the OS");
    drop(lock);
    std::fs::remove_dir_all(&dir).unwrap();
}
