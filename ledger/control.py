"""Control file validation with its last-valid fallback.

A control file that fails is ignored, the last valid copy stays in force,
and the caller escalates, so one bad commit cannot reach every host. The validators and the
owner's records are set one's, in verify/control.py."""

from __future__ import annotations

import json
import os
import re
import secrets
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from verify.control import (CEILING, DEFAULT_CONSTANTS, LEVELS, MODE, MODES, SET_ONE_KEYS, Ceiling,  # noqa: F401
                            Mode, ceiling_of, mode_of, validate_constants, validate_hosts)

_COMMIT = re.compile(r"\A[0-9a-f]{40}\Z")


def validate_pin(obj: Any) -> list[str]:
    if not isinstance(obj, dict) or set(obj) != {"schema", "every", "hosts"} or obj["schema"] != 1:
        return ["skill-pin is not a pin of schema 1"]
    if not isinstance(obj["hosts"], dict):
        return ["hosts is not an object"]
    named = [*obj["hosts"].values(), *([] if obj["every"] is None else [obj["every"]])]
    return [f"{c!r} is not a whole commit" for c in named if not isinstance(c, str) or not _COMMIT.match(c)]


_VALIDATORS: dict[str, Callable[[Any], list[str]]] = {
    "skill-pin": validate_pin,
    "constants.json": validate_constants,
    "hosts.json": validate_hosts,
}


@dataclass(frozen=True)
class Loaded:
    value: Any
    problems: list[str]
    from_copy: bool


def _replace(tmp: Path, path: Path, patience_s: float) -> None:
    deadline = time.monotonic() + patience_s
    while True:
        try:
            return os.replace(tmp, path)
        except PermissionError:
            # On Windows whoever has the file open stops the rename for a moment.
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.02)


def write_durably(path: Path, text: str, patience_s: float = 2.0, mode: int | None = None) -> None:
    """Whole or not at all. Two processes may write the same file. `mode` is the file's, where there is one."""
    tmp = path.with_name(f"{path.name}.{os.getpid()}-{secrets.token_hex(4)}.tmp")
    try:
        with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
            if mode is not None and os.name != "nt":
                os.fchmod(fh.fileno(), mode)      # before the text is in it
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        _replace(tmp, path, patience_s)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    if os.name != "nt":
        fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


class ControlCopy:
    """The local last-valid copy of each control file."""

    def __init__(self, directory: Path):
        self.directory = Path(directory)

    def load(self, name: str, text: str | None) -> Loaded:
        validate = _VALIDATORS.get(name)
        if validate is None:
            raise ValueError(f"{name} is not a validated control file")
        if text is None:
            problems = [f"{name} is missing"]
        else:
            try:
                value = json.loads(text)
            except (ValueError, RecursionError) as exc:
                problems = [f"{name} is not valid JSON: {exc}"]
            else:
                problems = validate(value)
                if not problems:
                    if self._last_valid(name, validate) != value:      # a supervisor asks at every cycle
                        self.directory.mkdir(parents=True, exist_ok=True)
                        write_durably(self.directory / name, json.dumps(value, indent=2, sort_keys=True) + "\n")
                    return Loaded(value, [], False)
        kept = self._last_valid(name, validate)
        if kept is None:
            return Loaded(None, problems, False)
        return Loaded(kept, problems, True)

    def _last_valid(self, name: str, validate: Callable[[Any], list[str]]) -> Any:
        path = self.directory / name
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, RecursionError):
            return None
        return value if not validate(value) else None
