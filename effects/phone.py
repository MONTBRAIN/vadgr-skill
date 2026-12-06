"""The effects on the phone: a build by its hash, and a pairing code at most once."""

from __future__ import annotations

from effects.kind import Found, Kind
from phone.device import Device, Unknown


def _install_look(tools, f: dict) -> Found:
    try:
        Device.checked(f["device"], f["package"])
        there = tools.phone.installed(f["device"], f["package"])
    except (Unknown, ValueError, AttributeError) as exc:
        return Found("unknown", str(exc))
    return Found("done", f["artifact"]) if there == f["artifact"] else Found("absent", there or "not installed")


def _install(tools, f: dict) -> list[str]:
    Device.checked(f["device"], f["package"])
    return tools.phone.command(f["device"], "install", "-r", str(tools.phone.apk(f["artifact"])))


def _pairing_look(tools, f: dict) -> Found:
    try:
        Device.checked(f["device"])
        return Found("done", "consumed") if tools.phone.consumed(f["request"]) else Found("absent", "")
    except (Unknown, ValueError, AttributeError) as exc:
        return Found("unknown", str(exc))


def _pair(tools, f: dict) -> list[str]:
    Device.checked(f["device"])
    return tools.phone.command(f["device"], "shell", "input", "text", tools.phone.code(f["request"]))


PHONE: dict[str, Kind] = {
    "install-build": Kind("install-build", ("device", "package", "artifact"), False, _install_look, _install),
    "pairing-code": Kind("pairing-code", ("device", "request"), True, _pairing_look, _pair)}
