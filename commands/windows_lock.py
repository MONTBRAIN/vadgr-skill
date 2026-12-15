"""The machine lock of Windows, taken by a WSL host. A process of Windows opens it and keeps it
while its input stays open, so the lock is free however the process that holds it here ends."""

from __future__ import annotations

import json
import subprocess
import threading

HOME = "C:\\vadgr"           # the Windows host made it; no option moves it, or the lock would exclude nobody
ANSWER_S = 30.0

_KEEP = r"""
$ErrorActionPreference = 'Stop'
$in = [Console]::In; $out = [Console]::Out
$folder = $in.ReadLine(); $holder = $in.ReadLine()
try {
  $lock = [IO.File]::Open([IO.Path]::Combine($folder, 'machine.lock'), 'OpenOrCreate', 'ReadWrite', 'None')
} catch {
  $why = $_.Exception.GetBaseException()
  if (($why.HResult -band 0xFFFF) -eq 32) { $out.WriteLine('busy') } else { $out.WriteLine('error ' + ($why.Message -replace '\s+', ' ')) }
  exit
}
$file = [IO.Path]::Combine($folder, 'machine.holder')
try { [IO.File]::WriteAllText($file, $holder) } catch { $out.WriteLine('error ' + ($_.Exception.GetBaseException().Message -replace '\s+', ' ')); exit }
$out.WriteLine('held')
$null = $in.ReadLine()
try { [IO.File]::Delete($file) } catch { }
$lock.Close()
"""
# It shares the file in every way, so a reader never stops the holder.
_READ = r"""
$ErrorActionPreference = 'Stop'
$path = [IO.Path]::Combine([Console]::In.ReadLine(), [Console]::In.ReadLine())
$file = [IO.File]::Open($path, 'Open', 'Read', 'ReadWrite, Delete')
[Console]::Out.Write((New-Object IO.StreamReader($file)).ReadToEnd())
"""


def _command(script: str) -> list[str]:
    return ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script]


def take(holder: str) -> subprocess.Popen | None:
    """The process that keeps the lock, or None while another process has it."""
    kept = subprocess.Popen(_command(_KEEP), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    late = threading.Timer(ANSWER_S, kept.kill)
    late.start()
    try:
        kept.stdin.write(f"{HOME}\n{holder}\n".encode("ascii"))
        kept.stdin.flush()
        said = kept.stdout.readline().decode("ascii", "replace").strip()
    except OSError:
        said = ""                # it ended before it read
    finally:
        late.cancel()
    if said == "held":
        return kept
    release(kept)
    if said == "busy":
        return None
    raise OSError(f"the lock of Windows cannot be taken: {said or 'no answer'}")


def held(kept: subprocess.Popen) -> bool:
    return kept.poll() is None


def release(kept: subprocess.Popen) -> None:
    try:
        kept.stdin.close()
    except OSError:
        pass                     # it ended first
    try:
        kept.wait(ANSWER_S)
    except subprocess.TimeoutExpired:
        kept.kill()
        kept.wait()
    kept.stdout.close()


def _read(name: str) -> str:
    """The text of a file of HOME, empty when there is none."""
    try:
        call = subprocess.run(_command(_READ), input=f"{HOME}\n{name}\n".encode("ascii"), capture_output=True,
                              timeout=ANSWER_S)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return call.stdout.decode("ascii", "replace")


def holder() -> str:
    """The text of the holder file, empty when there is none."""
    return _read("machine.holder")


def home_identity() -> dict | None:
    """The identity that setup of the Windows host wrote at HOME, or None when none can be read."""
    try:
        found = json.loads(_read("host.json"))
    except ValueError:
        return None
    return found if isinstance(found, dict) else None
