"""One read-only probe per connector. Each returns one fact and its reason, and
none raises, starts a server or reads a credential value."""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from commands.procs import Tree
from verify.verdict import MODEL

_TOOL_TIMEOUT_S = 20
_PING_TIMEOUT_S = 5
_MODEL_TIMEOUT_S = 180


@dataclass(frozen=True)
class Call:
    code: int | None   # None: the tool is absent or gave no answer in time
    out: str
    why: str


@dataclass(frozen=True)
class Probe:
    result: str        # pass, fail or not run
    why: str


@dataclass(frozen=True)
class Node:
    name: str
    addresses: list[str]
    online: bool


@dataclass(frozen=True)
class Tailnet:
    probe: Probe
    here: Node | None
    peers: list[Node]


Run = Callable[..., Call]          # (args, timeout_s, cwd=None)


def _text(file: Any) -> str:
    file.seek(0)
    return file.read().decode("utf-8", errors="replace").replace("\r\n", "\n")


def save(args: list[str], path: Path, timeout_s: float) -> Call:
    """The bytes that a tool prints, into that file."""
    with open(path, "wb") as out:
        return run_tool(args, timeout_s, into=out)


def run_tool(args: list[str], timeout_s: float, cwd: str | None = None, into: Any = None, env: dict | None = None,
             alone: bool = False) -> Call:
    """`env` replaces the environment of this process, as a judge needs that of git. `alone` starts the tool
    in no job and no group of its own: what it starts, as the agent's background service, outlives the call,
    and a call that gives no answer in time ends alone."""
    # Resolved here because Windows starts a .cmd shim only by its full name.
    tool = shutil.which(args[0])
    if tool is None:
        return Call(None, "", f"{args[0]} is not installed")
    env = {**(os.environ if env is None else env), "GH_PROMPT_DISABLED": "1", "NO_COLOR": "1"}
    # Files, not pipes: the answer is the tool's own exit, whatever a child it
    # left behind still holds open, and a long output never fills a pipe.
    try:
        out_file, err_file = tempfile.TemporaryFile(), tempfile.TemporaryFile()
    except OSError as exc:
        return Call(None, "", f"{args[0]} did not start: no file for its output: {exc.strerror}")
    with out_file, err_file:
        popen = dict(stdout=into or out_file, stderr=err_file, stdin=subprocess.DEVNULL, env=env, cwd=cwd,
                     creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        try:
            tree = None if alone else Tree([tool, *args[1:]], **popen)
            process = subprocess.Popen([tool, *args[1:]], **popen) if alone else tree.process
        except OSError as exc:
            return Call(None, "", f"{args[0]} did not start: {exc.strerror}")
        try:
            code = process.wait(timeout=timeout_s)
        except subprocess.TimeoutExpired:
            return Call(None, "", f"{args[0]} gave no answer in {timeout_s} s")
        finally:
            # Everything the call started ends with it, unless it was started alone.
            if tree is not None:
                tree.end()
            elif process.poll() is None:
                process.kill()
                process.wait()
        out, err = (_text(f) for f in (out_file, err_file))
    said = (err.strip() or out.strip()).splitlines()
    why = "" if code == 0 else (said[-1] if said else f"{args[0]} exited {code}")
    return Call(code, out, why)


def _object(text: str) -> dict[str, Any] | None:
    try:
        obj = json.loads(text)
    except ValueError:
        return None
    return obj if isinstance(obj, dict) else None


def _node(obj: Any) -> Node | None:
    if not isinstance(obj, dict) or not isinstance(obj.get("HostName"), str):
        return None
    addresses = obj.get("TailscaleIPs")
    if not isinstance(addresses, list):
        addresses = []
    return Node(obj["HostName"], [a for a in addresses if isinstance(a, str)], obj.get("Online") is True)


def tailnet(run: Run) -> Tailnet:
    def failed(why: str) -> Tailnet:
        return Tailnet(Probe("fail", why), None, [])

    call = run(["tailscale", "status", "--json"], _TOOL_TIMEOUT_S)
    if call.code != 0:
        return failed(call.why or "tailscale failed")
    obj = _object(call.out)
    if obj is None:
        return failed("tailscale gave no readable status")
    if obj.get("BackendState") != "Running":
        return failed(f"tailscale is {obj.get('BackendState')}")
    here = _node(obj.get("Self"))
    if here is None:
        return failed("tailscale does not name this node")
    peers = obj.get("Peer") if isinstance(obj.get("Peer"), dict) else {}
    return Tailnet(Probe("pass", ""), here, [n for n in map(_node, peers.values()) if n is not None])


def answers(run: Run, node: Node) -> Probe:
    if not node.addresses:
        return Probe("fail", "the node has no address")
    call = run(["tailscale", "ping", "--c", "1", "--timeout", f"{_PING_TIMEOUT_S}s", "--until-direct=false",
                node.addresses[0]], _PING_TIMEOUT_S + 5)
    return Probe("pass", "") if call.code == 0 else Probe("fail", call.why)


def github(run: Run, machine_account: str) -> Probe:
    call = run(["gh", "api", "user", "--jq", ".login"], _TOOL_TIMEOUT_S)
    if call.code != 0:
        return Probe("fail", call.why)
    if call.out.strip().lower() != machine_account.lower():
        return Probe("fail", "the login is not the machine account")
    return Probe("pass", "")


def agent(run: Run) -> Probe:
    call = run(["claude", "auth", "status", "--json"], _TOOL_TIMEOUT_S)
    if call.code is None:
        return Probe("fail", call.why)
    # The answer also holds the account's email and organisation, so nothing
    # of it but this one value may leave here, not even as a reason.
    obj = _object(call.out) or {}
    if call.code == 0 and obj.get("loggedIn") is True:
        return Probe("pass", "")
    return Probe("fail", "the agent is not logged in")


def fable(run: Run, empty: str | None = None) -> Probe:
    """One small paid question, asked from an empty folder: what answered it is in the answer."""
    call = run(["claude", "-p", "Answer with the one word: ready", "--model", "fable", "--output-format", "json",
                "--no-session-persistence", "--strict-mcp-config", "--tools", ""], _MODEL_TIMEOUT_S, cwd=empty)
    if call.code is None:
        return Probe("fail", call.why)
    obj = _object(call.out) or {}
    used = obj.get("modelUsage")
    if call.code != 0 or obj.get("is_error") is not False or not isinstance(used, dict):
        return Probe("fail", "this login gets no answer from Fable")
    if len(used) != 1 or not MODEL.fullmatch(next(iter(used))):
        return Probe("fail", "this login cannot use Fable")
    return Probe("pass", "")


def _read(conn: socket.socket, size: int) -> bytes:
    data = b""
    while len(data) < size:
        part = conn.recv(size - len(data))
        if not part:
            raise ValueError("the answer ended early")
        data += part
    return data


def phone(address: tuple[str, int] = ("127.0.0.1", 5037), timeout_s: float = 5) -> Probe:
    # The server's own protocol: the adb command would start a server.
    try:
        with socket.create_connection(address, timeout=timeout_s) as conn:
            conn.settimeout(timeout_s)
            conn.sendall(b"000chost:devices")
            if _read(conn, 4) != b"OKAY":
                return Probe("fail", "the ADB server refused")
            text = _read(conn, int(_read(conn, 4), 16)).decode("utf-8", "replace")
    except ValueError:
        return Probe("fail", "the ADB server gave no readable answer")
    except OSError:
        return Probe("fail", "no ADB server answers")
    states = [line.rpartition("\t")[2] for line in text.splitlines() if line.strip()]
    if states == ["device"]:
        return Probe("pass", "")
    if not states:
        return Probe("fail", "no phone is attached")
    if len(states) > 1:
        return Probe("fail", f"{len(states)} devices are attached")
    return Probe("fail", f"the phone is {states[0]}")
