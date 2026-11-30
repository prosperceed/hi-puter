import logging
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from hi_puter.core.errors import AudioError, LifecycleError
from hi_puter.core.paths import AppPaths
from hi_puter.runtime import daemon, lifecycle
from hi_puter.runtime.status import ERROR, LISTENING, STARTING, read_status, write_status


@pytest.fixture
def paths(tmp_path: Path) -> AppPaths:
    app_paths = AppPaths(
        tmp_path / "config", tmp_path / "data", tmp_path / "state", tmp_path / "run"
    )
    app_paths.ensure()
    return app_paths


class FakeProcess:
    """A stand-in for the background process that writes statuses on a schedule."""

    def __init__(self, paths: AppPaths, script: list[tuple[str, str]], exits: bool = False) -> None:
        self.pid = 4242
        self.exit_code: int | None = None
        self.launch: dict[str, Any] = {}

        def play() -> None:
            for state, detail in script:
                time.sleep(0.02)
                write_status(paths.status_file, state, detail)
            if exits:
                time.sleep(0.02)
                self.exit_code = 1

        threading.Thread(target=play, daemon=True).start()

    def poll(self) -> int | None:
        return self.exit_code

    def wait(self) -> int:
        return self.exit_code or 0


def fake_popen(monkeypatch: pytest.MonkeyPatch, process: FakeProcess) -> None:
    def popen(_argv: list[str], **kwargs: Any) -> FakeProcess:
        process.launch = kwargs
        return process

    monkeypatch.setattr(lifecycle.subprocess, "Popen", popen)
    monkeypatch.setattr(lifecycle, "is_running", lambda _paths: False)


def test_start_waits_until_listening_and_reports_progress(
    paths: AppPaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    process = FakeProcess(
        paths,
        [(STARTING, "Checking speech packages"), (STARTING, "Opening the microphone"),
         (LISTENING, "Say Nova")],
    )  # fmt: skip
    fake_popen(monkeypatch, process)
    steps: list[str] = []
    started = lifecycle.start(paths, on_progress=steps.append, poll=0.01)
    assert started.ready and started.pid == 4242
    assert steps == ["Checking speech packages", "Opening the microphone"]
    assert process.launch["stdin"] is lifecycle.subprocess.DEVNULL


def test_start_reports_the_daemons_own_error(
    paths: AppPaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_popen(
        monkeypatch, FakeProcess(paths, [(ERROR, "No microphone is available.")], exits=True)
    )
    with pytest.raises(LifecycleError, match="No microphone is available"):
        lifecycle.start(paths, poll=0.01)
    assert not paths.pid_file.exists()


def test_start_explains_a_silent_exit(paths: AppPaths, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_popen(monkeypatch, FakeProcess(paths, [], exits=True))
    with pytest.raises(LifecycleError, match="--foreground"):
        lifecycle.start(paths, poll=0.01)


def test_start_gives_up_waiting_without_failing(
    paths: AppPaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_popen(monkeypatch, FakeProcess(paths, [(STARTING, "Loading speech recognition")]))
    started = lifecycle.start(paths, timeout=0.2, poll=0.01)
    assert not started.ready  # still starting in the background


def test_launch_options_per_platform(monkeypatch: pytest.MonkeyPatch) -> None:
    assert lifecycle._launch_options(foreground=True) == {}
    monkeypatch.setattr(lifecycle.os, "name", "posix")
    assert lifecycle._launch_options(foreground=False) == {"start_new_session": True}
    monkeypatch.setattr(lifecycle.os, "name", "nt")
    flags = lifecycle._launch_options(foreground=False)["creationflags"]
    assert flags & 0x8 and flags & 0x200  # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP


def test_status_round_trip(paths: AppPaths) -> None:
    assert read_status(paths.status_file) is None
    write_status(paths.status_file, ERROR, "Speech packages are missing")
    status = read_status(paths.status_file)
    assert status is not None and (status.state, status.detail) == (
        ERROR,
        "Speech packages are missing",
    )


# -- the daemon --------------------------------------------------------------------------------


def test_a_failed_check_starts_no_background_threads(
    paths: AppPaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Background threads alive at exit are what made Python segfault on the way out."""

    def missing() -> None:
        raise AudioError(daemon.SPEECH_MISSING)

    monkeypatch.setattr(daemon, "_check_speech_packages", missing)
    before = threading.active_count()
    code = daemon.run(paths, threading.Event(), logging.getLogger("test"))
    assert code == 1
    assert threading.active_count() == before
    status = read_status(paths.status_file)
    assert status is not None and status.state == ERROR and "pipx reinstall" in status.detail


def test_stop_file_stops_the_loop(paths: AppPaths) -> None:
    stop = threading.Event()
    watcher = threading.Thread(target=daemon._watch_stop_file, args=(paths.stop_file, stop))
    watcher.start()
    paths.stop_file.touch()
    assert stop.wait(2)
    watcher.join(2)


def test_the_model_is_kept_warm_in_the_background(monkeypatch: pytest.MonkeyPatch) -> None:
    from fakes import FakeAdapter, ScriptedModel

    from hi_puter.brain.assistant import Assistant
    from hi_puter.brain.llm import ChatReply
    from hi_puter.brain.tools import build_toolbox
    from hi_puter.core.config import Config

    monkeypatch.setattr(daemon, "WARM_CHECK_SECONDS", 0.01)
    assistant = Assistant(build_toolbox(FakeAdapter(), Config()), ScriptedModel(ChatReply("Hi.")))
    stop = threading.Event()
    keeper = threading.Thread(
        target=daemon._keep_warm, args=(assistant, logging.getLogger("t"), stop)
    )
    keeper.start()
    deadline = time.monotonic() + 2
    while not assistant.ready and time.monotonic() < deadline:
        time.sleep(0.01)
    stop.set()
    keeper.join(2)
    assert assistant.ready and not keeper.is_alive()
