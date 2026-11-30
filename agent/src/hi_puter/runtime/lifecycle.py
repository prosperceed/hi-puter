import contextlib
import os
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import psutil

from hi_puter.core.errors import LifecycleError
from hi_puter.core.paths import AppPaths
from hi_puter.runtime.status import ERROR, LISTENING, read_status

READY_TIMEOUT_SECONDS = 600.0  # the first start downloads the speech model
STOP_GRACE_SECONDS = 20.0  # time to unload the model and close the microphone
UNEXPECTED_EXIT = "Hi-Puter stopped while starting. Run hi-puter start --foreground to see why."


@dataclass(frozen=True)
class Started:
    pid: int
    ready: bool  # False if it was still starting when we stopped waiting


def _identity(pid: int) -> bool:
    try:
        return "hi_puter" in " ".join(psutil.Process(pid).cmdline())
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        return False


def _read_pid(paths: AppPaths) -> int | None:
    try:
        return int(paths.pid_file.read_text().strip())
    except (OSError, ValueError):
        return None


def is_running(paths: AppPaths) -> bool:
    pid = _read_pid(paths)
    return pid is not None and psutil.pid_exists(pid) and _identity(pid)


def _launch_options(foreground: bool) -> dict[str, Any]:
    if foreground:
        return {}
    if os.name == "nt":
        # Detached and in its own process group: no console window, and closing the
        # terminal (or Ctrl+C in it) doesn't take Hi-Puter down with it.
        flags = getattr(subprocess, "DETACHED_PROCESS", 0x8)
        flags |= getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x200)
        return {"creationflags": flags}
    return {"start_new_session": True}


def start(
    paths: AppPaths,
    foreground: bool = False,
    *,
    on_progress: Callable[[str], None] | None = None,
    timeout: float = READY_TIMEOUT_SECONDS,
    poll: float = 0.5,
) -> Started:
    """Start the background process and wait until it is listening (or report why not)."""
    if is_running(paths):
        raise LifecycleError("Hi-Puter is already running.")
    paths.runtime_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    paths.status_file.unlink(missing_ok=True)
    paths.stop_file.unlink(missing_ok=True)
    quiet = subprocess.DEVNULL
    process = subprocess.Popen(
        [sys.executable, "-m", "hi_puter.runtime.daemon"],
        stdin=quiet,
        stdout=None if foreground else quiet,
        stderr=None if foreground else quiet,
        **_launch_options(foreground),
    )
    paths.pid_file.write_text(str(process.pid))
    if os.name != "nt":
        os.chmod(paths.pid_file, 0o600)
    if foreground:
        code = process.wait()
        paths.pid_file.unlink(missing_ok=True)
        if code != 0:
            raise LifecycleError(_failure(paths))
        return Started(process.pid, ready=True)

    deadline = time.monotonic() + timeout
    last = ""
    while time.monotonic() < deadline:
        if process.poll() is not None:
            paths.pid_file.unlink(missing_ok=True)
            raise LifecycleError(_failure(paths))
        status = read_status(paths.status_file)
        if status is not None:
            if status.state == LISTENING:
                return Started(process.pid, ready=True)
            if status.state == ERROR:
                with contextlib.suppress(LifecycleError):  # it may already have exited
                    stop(paths)
                raise LifecycleError(status.detail or UNEXPECTED_EXIT)
            if status.detail and status.detail != last and on_progress is not None:
                on_progress(status.detail)
                last = status.detail
        time.sleep(poll)
    return Started(process.pid, ready=False)


def _failure(paths: AppPaths) -> str:
    status = read_status(paths.status_file)
    if status is not None and status.state == ERROR and status.detail:
        return status.detail
    return UNEXPECTED_EXIT


def stop(paths: AppPaths, grace: float = STOP_GRACE_SECONDS) -> None:
    """Ask the process to finish cleanly; force it only if it doesn't within `grace` seconds."""
    pid = _read_pid(paths)
    if pid is None or not psutil.pid_exists(pid):
        paths.pid_file.unlink(missing_ok=True)
        raise LifecycleError("Hi-Puter is not running.")
    if not _identity(pid):
        paths.pid_file.unlink(missing_ok=True)
        raise LifecycleError("Refused to signal an unverified process.")
    process = psutil.Process(pid)
    paths.stop_file.touch()
    try:
        process.wait(grace)
    except psutil.TimeoutExpired:
        process.terminate()
        try:
            process.wait(5)
        except psutil.TimeoutExpired:
            process.kill()
            process.wait(5)
    finally:
        for leftover in (paths.pid_file, paths.stop_file, paths.status_file):
            leftover.unlink(missing_ok=True)
