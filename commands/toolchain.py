"""Setup steps 4, 5 and 6: the toolchains, as one table. The versions are read
from the product repositories' own workflow files."""

from __future__ import annotations

import hashlib
import http.client
import json
import os
import re
import tempfile
import time
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from commands.probes import Call, Run

_CHECK_TIMEOUT_S = 60
_INSTALL_TIMEOUT_S = 3600
_FETCH_TIMEOUT_S = 60       # for each read, so a stalled download ends
_FETCH_TOTAL_S = 1800       # for the whole file, so a trickle ends too


@dataclass(frozen=True)
class Fetch:
    """A file the install needs, kept only when its digest is the pinned one."""
    url: str
    path: str                   # may hold {home}
    sha256: str


@dataclass(frozen=True)
class Install:
    commands: list[list[str]]
    elevated: bool = False
    by_hand: bool = False       # only the owner can do it, such as a licence
    fetch: tuple[Fetch, ...] = ()   # downloaded before the commands run
    stale: tuple[str, ...] = ()     # lock files a killed command leaves, removed first


@dataclass(frozen=True)
class Tool:
    name: str
    step: int
    version: str                # ">=3.12", f"=={RUST}", or "any"
    check: dict[str, list[str]]
    install: dict[str, Install]
    pattern: str = r"\d+(?:\.\d+)+"
    fault: str = "does not run"  # what it means that the check ends with another code
    # What the answer must name, by platform. It is asked for in an empty folder, because the folder that
    # setup starts in can have an answer of its own.
    names: dict[str, str] = field(default_factory=dict)
    other: str = ""             # what it means that it names something else
    platforms: tuple[str, ...] = field(init=False)

    def __post_init__(self):
        object.__setattr__(self, "platforms", tuple(self.check))


@dataclass(frozen=True)
class Missing:
    tool: str
    why: str
    commands: list[list[str]]
    elevated: bool
    by_hand: bool
    fetch: tuple[Fetch, ...] = ()
    stale: tuple[str, ...] = ()


ALL = ("windows", "wsl", "linux", "macos")
NATIVE = ("windows", "linux", "macos")


def _same(platforms: tuple[str, ...], *args: str) -> dict[str, list[str]]:
    return {p: list(args) for p in platforms}


def _winget(package: str, elevated: bool = False) -> Install:
    return Install([["winget", "install", "--exact", "--id", package, "--silent", "--accept-package-agreements",
                     "--accept-source-agreements"]], elevated)


_APT_UPDATE = ["sudo", "-n", "apt-get", "update"]


def _apt(*packages: str) -> Install:
    # A fresh image has empty package lists, and every install would fail.
    return Install([_APT_UPDATE, ["sudo", "-n", "apt-get", "install", "-y", "--no-install-recommends", *packages]],
                   elevated=True)


_BREW = "/opt/homebrew/bin/brew"


def _brew(*args: str) -> Install:
    return Install([[_BREW, "install", *args]])


def _hand(*commands: list[str]) -> Install:
    return Install(list(commands), by_hand=True)


# The profile is minimal and the default is set, so a build that names no
# toolchain still uses the pinned one.
RUST = "1.97.1"


def _rust(rustup: str) -> list[list[str]]:
    return [[rustup, "toolchain", "install", RUST, "--profile", "minimal", "--component", "clippy,rustfmt"],
            [rustup, "default", RUST]]


# Homebrew keeps this formula off the path.
_MAC_RUST = "/opt/homebrew/opt/rustup/bin"
# Pinned with the digest GitHub lists for the release asset, checked against a
# download on 2026-12-03. A newer release changes both lines together.
_BREW_PACKAGE = "{home}/tools/Homebrew.pkg"
_BREW_FETCH = Fetch("https://github.com/Homebrew/brew/releases/download/7.0.14/Homebrew.pkg", _BREW_PACKAGE,
                    "8d7adb3cf2cd26a6fcdc3b93570e7e1ce79e832d780a52e5ba672a303dbf3789")
# Ubuntu's own gh is older than 2.81, the first that lists the stored logins as
# JSON. The Linux hosts are x86_64.
_GH_DEB = "{home}/tools/gh_2.104.0_linux_amd64.deb"
_GH_FETCH = Fetch("https://github.com/cli/cli/releases/download/v2.104.0/gh_2.104.0_linux_amd64.deb", _GH_DEB,
                  "f90d578cbc4c3b067dfc4a1a540cef41faef64eebfb280b548ab32455977a21f")
_GH_LINUX = Install([_APT_UPDATE, ["sudo", "-n", "apt-get", "install", "-y", "--no-install-recommends", _GH_DEB]],
                    elevated=True, fetch=(_GH_FETCH,))
_FLUTTER, _SDK = "{home}/tools/flutter", "{home}/tools/android-sdk"
FLUTTER_URL = "https://github.com/flutter/flutter.git"
_FLUTTER_CHECK = {"windows": [f"{_FLUTTER}/bin/flutter.bat", "--version"],
                  **{p: [f"{_FLUTTER}/bin/flutter", "--version"] for p in ("linux", "macos")}}


def _flutter(platform: str) -> Install:
    """Each command can run again over whatever a cut left, where a clone
    refuses a folder that is already there; the locks a killed git leaves go
    first. The last command fetches Flutter's own Dart SDK under the install
    limit, which takes longer than a check may."""
    return Install([["git", "init", "-q", _FLUTTER],
                    ["git", "-C", _FLUTTER, "config", "remote.origin.url", FLUTTER_URL],
                    ["git", "-C", _FLUTTER, "fetch", "-q", "--depth", "1", "origin",
                     "+refs/tags/3.44.0:refs/tags/3.44.0"],
                    ["git", "-C", _FLUTTER, "checkout", "-q", "--force", "3.44.0"],
                    _FLUTTER_CHECK[platform] + ["--machine"]],
                   stale=tuple(f"{_FLUTTER}/.git/{name}" for name in (
                       "index.lock", "shallow.lock", "HEAD.lock", "config.lock", "packed-refs.lock",
                       "refs/tags/3.44.0.lock")))
# What a session works a screen with, in a folder of the host's own, so no work on that product changes
# the tools that do it. Each file of it, and of what it needs, is pinned by its digest in desktop.txt.
_CUA_FILES = str(Path(__file__).with_name("desktop.txt"))
_CUA_HOME, _CUA_NAME = "{home}/tools/desktop", "vadgr-computer-use"
_CUA = {"windows": f"{_CUA_HOME}/Scripts/vadgr-cua.exe", **{p: f"{_CUA_HOME}/bin/vadgr-cua" for p in ("linux", "macos")}}
_CUA_PYTHON = {"windows": ("python", f"{_CUA_HOME}/Scripts/python.exe"), "linux": ("python3", f"{_CUA_HOME}/bin/python"),
               "macos": ("/opt/homebrew/bin/python3.12", f"{_CUA_HOME}/bin/python")}


def _cua(platform: str) -> Install:
    base, own = _CUA_PYTHON[platform]
    return Install([[base, "-m", "venv", "--clear", _CUA_HOME],
                    [own, "-m", "pip", "install", "-q", "--require-hashes", "--only-binary", ":all:", "-r", _CUA_FILES]])


# What the cua suite needs on Linux, as its test workflow installs it, and what the released tools need there.
_DESKTOP = ("xvfb", "xdotool", "scrot", "python3-gi", "gir1.2-atspi-2.0", "at-spi2-core", "wl-clipboard")
_VSWHERE = r"C:\Program Files (x86)\Microsoft Visual Studio\Installer\vswhere.exe"

# Without the workload the installer ends well and brings no compiler.
_BUILD_TOOLS = Install([_winget("Microsoft.VisualStudio.2022.BuildTools").commands[0]
                        + ["--override", "--quiet --wait --add Microsoft.VisualStudio.Workload.VCTools "
                           "--includeRecommended"]], elevated=True)

TOOLS: tuple[Tool, ...] = (
    # step 4, common
    Tool("homebrew", 4, "any", {"macos": [_BREW, "--version"]},
         {"macos": Install([["sudo", "-n", "installer", "-pkg", _BREW_PACKAGE, "-target", "/"]], elevated=True,
                           fetch=(_BREW_FETCH,))}),
    Tool("git", 4, ">=2.43", _same(ALL, "git", "--version"),
         {"windows": _winget("Git.Git", True), "wsl": _apt("git"), "linux": _apt("git"), "macos": _brew("git")}),
    Tool("gh", 4, ">=2.81", _same(ALL, "gh", "--version"),
         {"windows": _winget("GitHub.cli", True), "wsl": _GH_LINUX, "linux": _GH_LINUX, "macos": _brew("gh")}),
    Tool("python", 4, ">=3.12",
         {"windows": ["python", "--version"], **_same(("wsl", "linux"), "python3", "--version"),
          "macos": ["/opt/homebrew/bin/python3.12", "--version"]},
         {"windows": _winget("Python.Python.3.12"), "wsl": _apt("python3", "python3-venv"),
          "linux": _apt("python3", "python3-venv"), "macos": _brew("python@3.12")}),
    Tool("rust", 4, f"=={RUST}",
         {**_same(("windows", "linux"), "rustc", "--version"), "macos": [f"{_MAC_RUST}/rustc", "--version"]},
         # winget changes no PATH of this process, so rustup is named where it puts it.
         {"windows": Install(_winget("Rustlang.Rustup").commands + _rust("{user}\\.cargo\\bin\\rustup.exe")),
          "linux": Install(_apt("rustup").commands + _rust("rustup"), elevated=True),
          "macos": Install(_brew("rustup").commands + _rust(f"{_MAC_RUST}/rustup"))}),
    Tool("node", 4, ">=22", _same(NATIVE, "node", "--version"),
         {"windows": _winget("OpenJS.NodeJS.LTS", True), "linux": Install([
             ["sudo", "-n", "snap", "install", "node", "--classic", "--channel=22"]], elevated=True),
          "macos": _brew("node")}, r"\d+(?:\.\d+)*"),
    # cua's Windows relay is Go, and its gate rebuilds it.
    Tool("go", 4, ">=1.24", _same(NATIVE, "go", "version"),
         {"windows": _winget("GoLang.Go", True),
          "linux": Install([["sudo", "-n", "snap", "install", "go", "--classic"]], elevated=True),
          "macos": _brew("go")}),
    # step 5, the platform's own package
    Tool("desktop test packages", 5, "any", {"linux": ["dpkg", "-s", *_DESKTOP]}, {"linux": _apt(*_DESKTOP)}),
    Tool("c compiler", 5, "any",
         {"windows": [_VSWHERE, "-latest", "-products", "*", "-requires",
                      "Microsoft.VisualStudio.Component.VC.Tools.x86.x64", "-property", "installationVersion"],
          "linux": ["cc", "--version"], "macos": ["cc", "--version"]},
         {"windows": _BUILD_TOOLS, "linux": _apt("build-essential"),
          "macos": _hand(["xcode-select", "--install"])}),
    Tool("dotnet", 5, ">=8", {"windows": ["dotnet", "--list-sdks"]},
         {"windows": _winget("Microsoft.DotNet.SDK.8", True)}),
    Tool("xcode", 5, "any", {"macos": ["xcodebuild", "-version"]},
         {"macos": _hand(["xcodebuild", "-license", "accept"])}),
    Tool("fuse", 5, "any", {"linux": ["fusermount3", "--version"]}, {"linux": _apt("fuse3", "libfuse2t64")}),
    Tool("desktop server", 5, "==0.7.8", {p: [_CUA[p], "--version"] for p in NATIVE}, {p: _cua(p) for p in NATIVE}),
    Tool("desktop server of the sessions", 5, "any", _same(NATIVE, "claude", "mcp", "get", _CUA_NAME),
         {p: Install([["claude", "mcp", "add", "--scope", "user", _CUA_NAME, "--", _CUA[p], "--transport", "stdio"]]) for p in NATIVE},
         fault="is not added", names=_CUA, other=f"is another copy: run `claude mcp remove {_CUA_NAME} -s user`, and setup again"),
    # command line only: what the install script needs
    Tool("curl", 5, "any", {"wsl": ["curl", "--version"]}, {"wsl": _apt("curl", "ca-certificates")}),
    Tool("tar", 5, "any", {"wsl": ["tar", "--version"]}, {"wsl": _apt("tar")}),
    # step 6, the device tools
    Tool("java", 6, ">=17", _same(NATIVE, "java", "--version"),
         {"windows": _winget("EclipseAdoptium.Temurin.17.JDK", True), "linux": _apt("openjdk-17-jdk-headless"),
          "macos": _brew("--cask", "temurin@17")},
         # The first line only: a later one names a 64-Bit VM.
         r"\A(?:openjdk|java) (\d+(?:\.\d+)*)"),
    Tool("adb", 6, "any", _same(NATIVE, "adb", "--version"),
         {"windows": _winget("Google.PlatformTools"), "linux": _apt("adb"),
          "macos": _brew("--cask", "android-platform-tools")}),
    # In the host's own folder, so the owner's own Flutter is neither used nor moved.
    Tool("flutter", 6, "==3.44.0", _FLUTTER_CHECK, {p: _flutter(p) for p in NATIVE}),
    # Gradle brings every package of the SDK once this file is there, and only a person accepts a licence.
    # What was accepted is a line of 40 digits.
    Tool("android licences", 6, "any",
         _same(NATIVE, "git", "-C", f"{_SDK}/licenses", "grep", "--no-index", "-hE", "[0-9a-f]{40}", "--", "android-sdk-license"),
         {p: _hand(["sdkmanager", f"--sdk_root={_SDK}", "--licenses"]) for p in NATIVE},
         fault="are not accepted: put there a copy of the folder `licenses` of an SDK where you accepted them, or use the command line tools of Android"),
)


def bin_folders(platform: str, home: Path) -> list[str]:
    """The folders of this table's tools that are on no path by themselves."""
    own = [f"{home.as_posix()}/tools/flutter/bin"]
    return [*own, _MAC_RUST, "/opt/homebrew/bin"] if platform == "macos" else own


def applies(tool: Tool, platform: str) -> bool:
    return platform in tool.platforms


def _numbers(text: str) -> tuple[int, ...]:
    return tuple(int(n) for n in text.split("."))


def _satisfies(tool: Tool, call: Call, named: str = "") -> str:
    """The reason the tool does not do, or nothing."""
    if call.code is None:
        return "is not installed"
    if call.code != 0:
        return tool.fault
    if named not in call.out:
        return tool.other
    if tool.version == "any":
        return "" if call.out.strip() else "gives no version"
    wanted = _numbers(tool.version[2:])
    # Some tools list several versions, one per line; any of them will do.
    found = [m.group(m.lastindex or 0) for line in call.out.splitlines() if (m := re.search(tool.pattern, line))]
    if not found:
        return f"gives no version and needs {tool.version}"
    for text in found:
        have = _numbers(text)
        if have == wanted if tool.version.startswith("==") else have >= wanted:
            return ""
    return f"needs {tool.version}"


def _fill(command: list[str], home: Path | None) -> list[str]:
    """`{user}` is the home of this account, `{home}` the work root."""
    command = [part.replace("{user}", str(Path.home())) for part in command]
    return command if home is None else [part.replace("{home}", home.as_posix()) for part in command]


def _flutter_kept(home: Path) -> Call:
    """What Flutter wrote of its own version."""
    try:
        held = json.loads((home / "tools" / "flutter" / "bin" / "cache" / "flutter.version.json").read_text(encoding="utf-8"))
        return Call(0, str(held["flutterVersion"]), "")
    except (OSError, ValueError, KeyError, TypeError):
        return Call(None, "", "")


def missing(run: Run, platform: str, step: int, home: Path | None = None, *, still: bool = False) -> list[Missing]:
    """`still` changes nothing: Flutter's own command fetches its SDK on the first run and locks its
    folder on each, so then its file is read."""
    out = []
    for tool in TOOLS:
        if tool.step != step or not applies(tool, platform):
            continue
        command = _fill(tool.check[platform], home)
        if still and tool.name == "flutter":
            call = _flutter_kept(home)
        elif tool.names:
            try:
                with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as empty:
                    call = run(command, _CHECK_TIMEOUT_S, cwd=empty)
            except OSError:
                call = None
        else:
            call = run(command, _CHECK_TIMEOUT_S)
        why = ("cannot be asked for: there is no empty folder" if call is None
               else _satisfies(tool, call, *_fill([tool.names.get(platform, "")], home)))
        if why:
            install = tool.install[platform]
            commands = [_fill(c, home) for c in install.commands]
            out.append(Missing(tool.name, f"{tool.name} {why}", commands, install.elevated, install.by_hand,
                               install.fetch, install.stale))
    return out


def download(item: Fetch, home: Path | None) -> bool:
    """Whether the file is now there with the pinned digest. A file with any
    other digest is never kept, not even under a temporary name."""
    path = Path(_fill([item.path], home)[0])
    partial = path.with_name(path.name + ".partial")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        digest, ends = hashlib.sha256(), time.monotonic() + _FETCH_TOTAL_S
        with urllib.request.urlopen(item.url, timeout=_FETCH_TIMEOUT_S) as answer, open(partial, "wb") as out:
            # read1 returns what has arrived, so the clock is read during a trickle too.
            while chunk := answer.read1(1 << 16):
                if time.monotonic() > ends:
                    raise TimeoutError(f"{item.url} took longer than {_FETCH_TOTAL_S} s")
                digest.update(chunk)
                out.write(chunk)
        if digest.hexdigest() != item.sha256:
            partial.unlink()
            return False
        os.replace(partial, path)
        return True
    except (OSError, ValueError, http.client.HTTPException):
        partial.unlink(missing_ok=True)
        return False


def ensure(run: Run, platform: str, step: int, is_elevated: Callable[[], bool],
           home: Path | None = None, *, fetch: Callable[[Fetch, Path | None], bool] = download) -> list[Missing]:
    return repaired(lambda: missing(run, platform, step, home), run, is_elevated, home, fetch=fetch)


def repaired(look: Callable[[], list[Missing]], run: Run, is_elevated: Callable[[], bool], home: Path | None = None, *,
             fetch: Callable[[Fetch, Path | None], bool] = download) -> list[Missing]:
    """What is left after each need that may be put right without a person was."""
    elevated: bool | None = None
    found = look()
    for item in found:
        if item.by_hand:
            continue
        if item.elevated:
            if elevated is None:
                elevated = is_elevated()
            if not elevated:
                continue
        if not all(fetch(f, home) for f in item.fetch):
            continue
        try:
            for stale in item.stale:
                Path(_fill([stale], home)[0]).unlink(missing_ok=True)
        except OSError:
            continue    # held or not a file: the install would fail, so it stays missing
        for command in item.commands:
            if run(command, _INSTALL_TIMEOUT_S).code != 0:
                break
    # What a command says is not believed: everything is looked at again.
    return look() if found else []
