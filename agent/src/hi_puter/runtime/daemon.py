"""The background process: listens for the wake name and runs the conversation.

Two rules keep it from crashing on the way out:
1. Everything that can fail (speech packages, audio library, microphone, settings) is checked
   before any background thread starts.
2. After cleaning up, it leaves with os._exit(). Letting Python tear itself down while
   native threads are still running (the model loader waiting on Ollama, PortAudio's
   microphone callback, Whisper's worker threads) can segfault, which desktops report as
   "python3 has stopped unexpectedly".
"""

import logging
import os
import signal
import sys
import time
from pathlib import Path
from threading import Event, Thread

from hi_puter.adapters.factory import get_adapter
from hi_puter.brain.assistant import Assistant
from hi_puter.brain.llm import LOAD_TIMEOUT_SECONDS
from hi_puter.core.config import load_config
from hi_puter.core.errors import ActionError, AudioError, ConfigError, ModelError
from hi_puter.core.logging import configure_logging
from hi_puter.core.paths import AppPaths, get_paths
from hi_puter.runtime.assemble import build_assistant
from hi_puter.runtime.status import ERROR, LISTENING, STARTING, write_status

SPEECH_MISSING = (
    "Speech packages are missing from this install. Update Hi-Puter with: pipx reinstall hi-puter"
)
PORTAUDIO_MISSING = "The PortAudio audio library is missing. Run: hi-puter setup"
MIC_MISSING = "No microphone is available. Plug one in or check hi-puter doctor."


WARM_CHECK_SECONDS = 15.0
WARM_RETRY_SECONDS = 120.0


def _keep_warm(assistant: Assistant, log: logging.Logger, stop: Event) -> None:
    """Load the model at start, and re-read the conversation whenever it falls out of the
    model's cache, so the user doesn't wait minutes for it on their next request."""
    if assistant.model is None:
        log.info("Language model disabled; only simple commands are available.")
        return
    name = getattr(assistant.model, "model", "the language model")
    while not stop.is_set():
        if assistant.needs_warming():
            started = time.monotonic()
            try:
                assistant.prime(timeout=LOAD_TIMEOUT_SECONDS)
            except ModelError as exc:
                log.warning("%s Simple commands still work.", exc)
            if assistant.ready:
                log.info("Language model %s is ready (%.0fs).", name, time.monotonic() - started)
            else:
                stop.wait(WARM_RETRY_SECONDS)  # Ollama is down or swamped; don't hammer it
        stop.wait(WARM_CHECK_SECONDS)


def _unload_model(assistant: Assistant, log: logging.Logger) -> None:
    unload = getattr(assistant.model, "unload", None)
    if unload is None:
        return
    try:
        unload()
        log.info("Language model unloaded.")
    except ModelError as exc:
        log.info("Could not unload the language model: %s", exc)


def _watch_stop_file(path: Path, stop: Event) -> None:
    """`hi-puter stop` asks by creating this file; it works the same on Windows and Linux."""
    while not stop.wait(0.5):
        if path.exists():
            stop.set()


def _check_speech_packages() -> None:
    try:
        import faster_whisper  # noqa: F401
        import numpy  # noqa: F401
        import webrtcvad  # noqa: F401
    except ImportError as exc:
        raise AudioError(SPEECH_MISSING) from exc
    try:
        import sounddevice  # noqa: F401
    except ImportError as exc:
        raise AudioError(SPEECH_MISSING) from exc
    except OSError as exc:  # the package is there but the system library isn't
        raise AudioError(PORTAUDIO_MISSING) from exc


def run(paths: AppPaths, stop: Event, log: logging.Logger) -> int:
    """Start everything, listen until asked to stop, and return the exit code."""

    def status(state: str, detail: str = "") -> None:
        write_status(paths.status_file, state, detail)

    status(STARTING, "Reading settings")
    try:
        config = load_config(paths.config_file)
        status(STARTING, "Checking speech packages")
        _check_speech_packages()
        from hi_puter.audio.cue import play_listening_cue
        from hi_puter.audio.listener import MicListener
        from hi_puter.runtime.voice_loop import VoiceLoop
        from hi_puter.speech.stt import WhisperTranscriber
        from hi_puter.speech.tts import make_synthesizer

        status(STARTING, "Loading speech recognition (the first start downloads about 150 MB)")
        log.info("Loading speech recognition model %s", config.stt.model)
        stt = WhisperTranscriber(config.stt.model, config.stt.compute_type, hint=config.wake.name)
        tts = make_synthesizer(config.tts.engine, config.tts.rate, config.tts.voice)
        status(STARTING, "Opening the microphone")
        try:
            listener = MicListener(
                stop,
                device=config.audio.device,
                vad_aggressiveness=config.audio.vad_aggressiveness,
                end_silence_ms=config.voice.end_silence_ms,
                max_seconds=config.audio.max_command_seconds,
            )
        except (OSError, RuntimeError) as exc:
            missing = "portaudio" in str(exc).lower()
            raise AudioError(PORTAUDIO_MISSING if missing else MIC_MISSING) from exc
        assistant = build_assistant(config, paths, get_adapter())
    except (AudioError, ConfigError, ActionError) as exc:
        log.error("%s", exc)
        status(ERROR, str(exc))
        return 1

    # Only now, with every check passed, do background threads start.
    Thread(target=_keep_warm, args=(assistant, log, stop), daemon=True).start()
    Thread(target=_watch_stop_file, args=(paths.stop_file, stop), daemon=True).start()
    loop = VoiceLoop(
        source=listener,
        stt=stt,
        tts=tts,
        assistant=assistant,
        wake_name=config.wake.name,
        wake_threshold=config.wake.threshold,
        voice=config.voice,
        stop=stop,
        chime=play_listening_cue,
        log_transcripts=config.logging.log_transcripts,
        dictation_pause_seconds=config.documents.pause_seconds,
        dictation_max_seconds=config.documents.max_minutes * 60,
    )
    with listener:
        status(LISTENING, f"Say “{config.wake.name.title()}”")
        loop.run()
    tts.close()
    _unload_model(assistant, log)
    paths.status_file.unlink(missing_ok=True)
    return 0


def main() -> None:
    stop = Event()

    def handler(_signum: int, _frame: object) -> None:
        stop.set()

    signal.signal(signal.SIGTERM, handler)
    signal.signal(signal.SIGINT, handler)
    paths = get_paths()
    paths.ensure()
    paths.stop_file.unlink(missing_ok=True)
    log = configure_logging(paths.log_file, foreground=sys.stderr.isatty())
    code = 1
    try:
        code = run(paths, stop, log)
    except Exception as exc:  # anything unexpected: report it instead of a traceback dump
        log.exception("Hi-Puter stopped because of an unexpected error")
        write_status(paths.status_file, ERROR, f"Unexpected error: {exc}")
    finally:
        paths.pid_file.unlink(missing_ok=True)
        paths.stop_file.unlink(missing_ok=True)
        if code != 0 and sys.stderr.isatty():
            print("Hi-Puter: see the message above, or run hi-puter doctor.", file=sys.stderr)
        logging.shutdown()
        sys.stdout.flush()
        sys.stderr.flush()
        # See the module docstring: never let the interpreter tear down live native threads.
        os._exit(code)


if __name__ == "__main__":
    main()
