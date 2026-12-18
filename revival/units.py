"""The revival units, one per system: at the logon and on the cadence, each runs the fixed
launcher and nothing else."""

from __future__ import annotations

import os
import plistlib
import shutil
import sys
from pathlib import Path
from typing import Callable
import xml.etree.ElementTree as ET
from xml.sax.saxutils import escape

from commands import probes
from commands.clones import remove_tree
from ledger.control import write_durably
from ledger.records import Record
from supervisor.canary import wanted
from supervisor.pairs import PairStore, SkillClone

_TIMEOUT_S = 60
_NAME, _LABEL = "vadgr-revival", "app.vadgr.revival"


def copy_app(source: Path, home: Path) -> str | None:
    """The launcher's own copy, which only setup replaces."""
    folder = Path(home) / "revival"
    app, new, old = folder / "app", folder / "app.new", folder / "app.old"
    try:
        folder.mkdir(parents=True, exist_ok=True)
        for left in (new, old):
            if left.exists():
                remove_tree(left)
        shutil.copytree(source, new, ignore=shutil.ignore_patterns("tests", "__pycache__"))
        if app.exists():
            os.replace(app, old)
        os.replace(new, app)
        if old.exists():
            remove_tree(old)
        return None
    except OSError as exc:
        return f"the launcher cannot be copied: {exc}"


def _is_link(path: Path) -> bool:
    return path.is_symlink() or (hasattr(os.path, "isjunction") and os.path.isjunction(path))


def link_skill(home: Path, skill: Path) -> str | None:
    """The skill of the session's folder is the skill clone's, whatever it is at."""
    link, skill = Path(home) / "agent" / ".claude" / "skills" / "vadgr", Path(skill)
    try:
        if not skill.is_dir():
            return f"{skill} is not there"
        link.parent.mkdir(parents=True, exist_ok=True)
        if _is_link(link):
            if link.resolve() == skill.resolve():
                return None
            os.rmdir(link) if os.name == "nt" else link.unlink()        # the link alone
        elif link.exists():
            return f"{link} is there and is not a link"
        if os.name == "nt":
            import _winapi
            _winapi.CreateJunction(str(skill), str(link))
        else:
            link.symlink_to(skill, target_is_directory=True)
        return None
    except OSError as exc:
        return f"the skill cannot be linked: {exc}"


def keep_path(home: Path) -> str | None:
    """The launcher finds the tools where setup found them."""
    try:
        (Path(home) / "revival").mkdir(parents=True, exist_ok=True)
        write_durably(Path(home) / "revival" / "path", os.environ.get("PATH", ""))
        return None
    except OSError as exc:
        return f"the path cannot be kept: {exc}"


def left_out(home: Path, skill: Path) -> list[str]:
    """What is not there of the launcher's copy, the link and the path. The copy is as old as the
    last setup, so it is not compared with the pair that runs."""
    folder, link = Path(home) / "revival", Path(home) / "agent" / ".claude" / "skills" / "vadgr"
    there = ((folder / "app" / "revival" / "launcher.py").is_file(), "the launcher is not there"), \
            (_is_link(link) and link.resolve() == Path(skill).resolve(), "the skill is not linked"), \
            ((folder / "path").is_file(), "the path of the launcher's tools is not kept")
    return [why for it_is, why in there if not it_is]


def first_pair(store: PairStore, clone: SkillClone, pin: str | None, records: list[Record], host: str) -> str | None:
    """Before the first start the pin is taken at once, or with none the newest commit that passed; a
    host that already runs a pair keeps it, verified, and follows by its handover."""
    pairs = store.read()
    if pairs is None:
        return "the record of the pairs cannot be read"
    why = clone.fetch()
    if why is not None:
        return why
    commit, why = (pairs.installed, None) if pairs.installed is not None else wanted(pin, pairs, clone, records, host)
    if why is not None:
        return why
    why = store.build(commit) or clone.checkout(commit)
    if why is None and pairs.installed is None:
        store.install(commit)
    return why


_TASK_NS = "http://schemas.microsoft.com/windows/2004/02/mit/task"
_ANOTHER = "the revival unit runs another home; give setup the home that it runs"


def task_xml(*, user: str, command: str, arguments: str, cadence_s: int, parallel: bool) -> str:
    repetition = f"<Repetition><Interval>PT{cadence_s}S</Interval><StopAtDurationEnd>false</StopAtDurationEnd></Repetition>"
    return f"""<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.4" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <Triggers>
    <LogonTrigger>{repetition}<Enabled>true</Enabled><UserId>{escape(user)}</UserId></LogonTrigger>
    <TimeTrigger>{repetition}<StartBoundary>2026-01-01T00:00:00</StartBoundary><Enabled>true</Enabled></TimeTrigger>
  </Triggers>
  <Principals><Principal id="Author">
    <UserId>{escape(user)}</UserId><LogonType>InteractiveToken</LogonType><RunLevel>LeastPrivilege</RunLevel>
  </Principal></Principals>
  <Settings>
    <MultipleInstancesPolicy>{"Parallel" if parallel else "IgnoreNew"}</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <AllowHardTerminate>true</AllowHardTerminate>
    <StartWhenAvailable>true</StartWhenAvailable>
    <Enabled>true</Enabled>
    <Hidden>true</Hidden>
    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>
    <Priority>4</Priority>
  </Settings>
  <Actions Context="Author"><Exec>
    <Command>{escape(command)}</Command><Arguments>{escape(arguments)}</Arguments>
  </Exec></Actions>
</Task>
"""


class Unit:
    """One host's unit: installed, read back, removed. Each answer is a reason or None."""

    def __init__(self, platform: str, host_id: str, home: Path, run: probes.Run, *, cadence_s: int, user_home: Path,
                 python: str = sys.executable, distro: str | None = None):
        self.platform, self.host_id, self.home, self._run = platform, host_id, Path(home), run
        self._cadence, self._user_home, self._python = cadence_s, Path(user_home), python
        self._distro = distro if distro is not None else os.environ.get("WSL_DISTRO_NAME", "")
        self._launcher = self.home / "revival" / "app" / "revival" / "launcher.py"
        self._task = f"vadgr\\{host_id}"

    def _call(self, *args: str) -> str | None:
        call = self._run(list(args), _TIMEOUT_S)
        return None if call.code == 0 else call.why or f"{args[0]} exited {call.code}"

    def _first(self, *calls: tuple[str, ...]) -> str | None:
        return next((why for c in calls for why in [self._call(*c)] if why is not None), None)

    # -- the words of each system --------------------------------------------------

    def _windows(self) -> tuple[str, str, str]:
        # With no console of its own, so no window is ever shown.
        pythonw = Path(self._python).with_name("pythonw.exe")
        python = str(pythonw) if pythonw.exists() else self._python
        return "whoami", python, f'-B "{self._launcher}" --home "{self.home}"'

    def _wsl(self) -> tuple[str, str, str]:
        # It holds a client open as long as it runs, or the distribution would end.
        inside = f'"{self._python}" -B "{self._launcher.as_posix()}" --home "{self.home.as_posix()}" --hold'
        return ("whoami.exe", r"C:\Windows\System32\conhost.exe",
                f'--headless wsl.exe -d "{self._distro}" --exec {inside}')

    def _create_task(self) -> str | None:
        if self.platform == "wsl" and not self._distro:
            # wsl.exe -d with nothing after it would start the default distribution.
            return "the WSL distribution cannot be named"
        whoami, command, arguments = self._windows() if self.platform == "windows" else self._wsl()
        call = self._run([whoami], _TIMEOUT_S)
        user = call.out.strip()
        if call.code != 0 or not user:
            return f"the account cannot be read: {call.why}"
        path = self.home / "revival" / "task.xml"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(task_xml(user=user, command=command, arguments=arguments, cadence_s=self._cadence,
                                 parallel=self.platform == "windows"), encoding="utf-16")
        shown = str(path)
        if self.platform == "wsl":
            call = self._run(["wslpath", "-w", str(path)], _TIMEOUT_S)
            if call.code != 0:
                return f"the path cannot be told to Windows: {call.why}"
            shown = call.out.strip()
        return self._call(self._schtasks, "/Create", "/TN", self._task, "/XML", shown, "/F")

    @property
    def _schtasks(self) -> str:
        return "schtasks" if self.platform == "windows" else "schtasks.exe"

    def _create_systemd(self) -> str | None:
        folder = self._user_home / ".config" / "systemd" / "user"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f"{_NAME}.service").write_text(f"""[Unit]
Description=vadgr revival

[Service]
Type=oneshot
KillMode=process
ExecStart="{self._python}" -B "{self._launcher.as_posix()}" --home "{self.home.as_posix()}"
""", encoding="utf-8", newline="\n")
        (folder / f"{_NAME}.timer").write_text(f"""[Unit]
Description=vadgr revival cadence
PartOf=graphical-session.target

[Timer]
OnActiveSec=0
OnUnitInactiveSec={self._cadence}
AccuracySec=10

[Install]
WantedBy=graphical-session.target
""", encoding="utf-8", newline="\n")
        return self._first(("systemctl", "--user", "daemon-reload"),
                           ("systemctl", "--user", "enable", "--now", f"{_NAME}.timer"))

    @property
    def _plist(self) -> Path:
        return self._user_home / "Library" / "LaunchAgents" / f"{_LABEL}.plist"

    def _domain(self) -> str:
        return "gui/" + self._run(["id", "-u"], _TIMEOUT_S).out.strip()

    def _create_agent(self) -> str | None:
        self._plist.parent.mkdir(parents=True, exist_ok=True)
        self._plist.write_bytes(plistlib.dumps({
            "Label": _LABEL, "RunAtLoad": True, "StartInterval": self._cadence, "AbandonProcessGroup": True,
            "ProgramArguments": [self._python, "-B", str(self._launcher), "--home", str(self.home)]}))
        self._call("launchctl", "bootout", f"{self._domain()}/{_LABEL}")     # when one is loaded
        return self._call("launchctl", "bootstrap", self._domain(), str(self._plist))

    # -- what is asked of it ---------------------------------------------------------

    def _runs_home(self) -> bool | None:
        """Whether the unit that is installed runs this home; None when none is. The task's name is the
        host's and the other units' are the account's, so a second home would take the unit over, and
        the supervisor of the first goes on until a reboot: two for one host."""
        if self.platform in ("windows", "wsl"):
            call = self._run([self._schtasks, "/Query", "/TN", self._task, "/XML"], _TIMEOUT_S)
            if call.code != 0:
                return None
            try:
                arguments = ET.fromstring(call.out.lstrip("\ufeff").strip()).findtext(f".//{{{_TASK_NS}}}Arguments") or ""
            except ET.ParseError:
                return False
            if self.platform == "wsl":
                return f'--home "{self.home.as_posix()}"' in arguments
            return f'--home "{self.home}"'.lower() in arguments.lower()        # a Windows path has no case
        try:
            if self.platform == "linux":
                text = (self._user_home / ".config" / "systemd" / "user" / f"{_NAME}.service").read_text(encoding="utf-8")
                return f'--home "{self.home.as_posix()}"' in text
            return plistlib.loads(self._plist.read_bytes())["ProgramArguments"][-2:] == ["--home", str(self.home)]
        except FileNotFoundError:
            return None
        except (OSError, ValueError, KeyError, TypeError, plistlib.InvalidFileException):
            return False

    def install(self) -> str | None:
        if '"' in str(self.home) or '"' in self._python:
            return "a path with a quotation mark cannot be given to the system"
        if self.platform == "linux" and any(c in path for path in (self.home.as_posix(), self._python, self._launcher.as_posix())
                                            for c in "%\\$"):
            return "a path with %, \\ or $ is rewritten by systemd in the command of a unit"
        if self._runs_home() is False:
            return _ANOTHER
        make: Callable[[], str | None] = {"windows": self._create_task, "wsl": self._create_task,
                                          "linux": self._create_systemd, "macos": self._create_agent}[self.platform]
        try:
            why = make()
        except OSError as exc:
            why = str(exc)
        return f"the revival unit cannot be installed: {why}" if why is not None else self.problem()

    def problem(self) -> str | None:
        """Read back from the system itself."""
        why = self._call(*{"windows": (self._schtasks, "/Query", "/TN", self._task, "/XML"),
                           "wsl": (self._schtasks, "/Query", "/TN", self._task, "/XML"),
                           "linux": ("systemctl", "--user", "is-enabled", f"{_NAME}.timer"),
                           "macos": ("launchctl", "print", f"{self._domain()}/{_LABEL}")}[self.platform])
        if why is not None:
            return f"the revival unit is not there: {why}"
        return _ANOTHER if self._runs_home() is False else None

    def start(self) -> str | None:
        """The unit run once now, by the system, so what it starts is in its tree and has its session: on macOS
        the tree that holds the privacy grants, on Linux the graphical session's environment."""
        if self.platform == "linux":
            # Without waiting for the oneshot: the wait for a holder is the caller's only clock.
            return self._call("systemctl", "--user", "start", "--no-block", f"{_NAME}.service")
        return self._call("launchctl", "kickstart", f"{self._domain()}/{_LABEL}")

    def remove(self) -> str | None:
        if self.platform in ("windows", "wsl"):
            self._call(self._schtasks, "/End", "/TN", self._task)      # a deleted task leaves its instance running
        if self.platform == "linux":
            self._call("systemctl", "--user", "disable", "--now", f"{_NAME}.timer")
            return self._call("systemctl", "--user", "stop", f"{_NAME}.service")
        return self._call(*{"windows": (self._schtasks, "/Delete", "/TN", self._task, "/F"),
                            "wsl": (self._schtasks, "/Delete", "/TN", self._task, "/F"),
                            "macos": ("launchctl", "bootout", f"{self._domain()}/{_LABEL}")}[self.platform])
