"""The background process's state, shared with `hi-puter start` through a small file."""

import json
import os
from dataclasses import dataclass
from pathlib import Path

STARTING, LISTENING, ERROR = "starting", "listening", "error"


@dataclass(frozen=True)
class Status:
    state: str
    detail: str = ""


def write_status(path: Path, state: str, detail: str = "") -> None:
    """Replace the status atomically, so a reader never sees half a file."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps({"state": state, "detail": detail}), encoding="utf-8")
    os.replace(temporary, path)


def read_status(path: Path) -> Status | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    return Status(str(data.get("state", "")), str(data.get("detail", "")))
