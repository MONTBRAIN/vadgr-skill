"""What lets this machine sleep, lock its screen or wait for a login. Setup puts right what it may,
and a host goes on reading it, since an update of the system can bring a setting back."""

from __future__ import annotations

import configparser
import getpass
import json
import re
from typing import Callable

from commands.probes import Run
from commands.toolchain import Missing

_TIMEOUT_S = 60
_BY_HAND = "only a person can set it, since it needs the password of the account"

# The names of the values of Winlogon alone: one of them can be a password.
_WINDOWS = r"""
$ErrorActionPreference = 'Stop'
function Read-Value($path, $name) { $k = Get-Item -LiteralPath $path -ErrorAction SilentlyContinue; if ($k -and $k.GetValueNames() -contains $name) { [string]$k.GetValue($name) } else { $null } }
$w = 'HKLM:\SOFTWARE\Microsoft\Windows NT\CurrentVersion\Winlogon'
$p = 'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Policies\System'
$d = Read-Value $w 'DefaultDomainName'
$seen = [ordered]@{
  saver = Read-Value 'HKCU:\Control Panel\Desktop' 'SCRNSAVE.EXE'
  rule = Read-Value 'HKCU:\Software\Policies\Microsoft\Windows\Control Panel\Desktop' 'SCRNSAVE.EXE'
  limit = Read-Value $p 'InactivityTimeoutSecs'
  auto = Read-Value $w 'AutoAdminLogon'
  mine = ((Read-Value $w 'DefaultUserName') -eq $env:USERNAME) -and (-not $d -or $d -eq '.' -or $d -eq $env:COMPUTERNAME)
  counted = (Get-Item -LiteralPath $w).GetValueNames() -contains 'AutoLogonCount'
  notice = [bool]((('LegalNoticeCaption', 'LegalNoticeText') | ForEach-Object { (Read-Value $w $_), (Read-Value $p $_) }) -join '' -replace '[\s\0]')
  clear = (Get-Item -LiteralPath $w).GetValueNames() -contains 'DefaultPassword'
}
$power = [ordered]@{ STANDBYIDLE = '29f6c1db-86da-48c5-9fdb-f2b67b1f44da'; HIBERNATEIDLE = '9d7815a6-7ee4-497e-8888-515a05f02364' }
$seen['ruled'] = @($power.Values | Where-Object { (Read-Value "HKLM:\SOFTWARE\Policies\Microsoft\Power\PowerSettings\$_" 'ACSettingIndex') -notin $null, '0' }).Count -gt 0
foreach ($n in $power.Keys) {
  $found = [regex]::Matches((powercfg.exe /qh SCHEME_CURRENT SUB_SLEEP $power[$n] | Out-String), '0x([0-9a-fA-F]{8})\s*$', 'Multiline')
  $seen[$n] = if ($found.Count -ge 2) { [Convert]::ToInt64($found[$found.Count - 2].Groups[1].Value, 16) } else { $null }
}
$seen | ConvertTo-Json -Compress
"""
_SLEEPS = {"STANDBYIDLE": ("sleeps", "standby-timeout-ac"), "HIBERNATEIDLE": ("hibernates", "hibernate-timeout-ac")}
_TARGETS = tuple(f"{name}.target" for name in ("sleep", "suspend", "hibernate", "hybrid-sleep", "suspend-then-hibernate"))
_SESSION, _SAVER = "org.gnome.desktop.session", "org.gnome.desktop.screensaver"
_GDM = "/etc/gdm3/custom.conf"


def _need(tool: str, why: str, *commands: list[str], elevated: bool = False) -> Missing:
    """One with no command is for a person."""
    return Missing(tool, f"{tool}: {why}", list(commands), elevated, not commands)


def _windows(run: Run) -> tuple[list[Missing], list[Missing]]:
    call = run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", _WINDOWS], _TIMEOUT_S)
    try:
        seen = json.loads(call.out)           # nothing is printed before the last line
    except (ValueError, RecursionError):
        seen = None
    if not isinstance(seen, dict) or not {"saver", "rule", "limit", "auto", "mine", "counted", "notice", "clear", "ruled", *_SLEEPS} <= set(seen):
        return [_need("settings", f"they cannot be read {call.why}".strip())], []
    found = []
    for name, (what, setting) in _SLEEPS.items():
        if seen[name] is None:
            found.append(_need("sleep", f"whether this machine {what} cannot be read"))
        elif seen[name] != 0:
            found.append(_need("sleep", f"this machine {what} after {seen[name]} s on mains power", ["powercfg.exe", "/change", setting, "0"]))
    if seen["ruled"] is not False:
        found.append(_need("sleep", "a policy lets this machine sleep on mains power"))
    if seen["rule"]:
        found.append(_need("lock", "a policy gives this account a screen saver"))
    elif seen["saver"]:
        found.append(_need("lock", "this account has a screen saver", ["reg.exe", "delete", r"HKCU\Control Panel\Desktop", "/v", "SCRNSAVE.EXE", "/f"]))
    if seen["limit"] not in (None, "0"):
        found.append(_need("lock", f"InactivityTimeoutSecs locks every account after {seen['limit']} s"))
    login = []
    wrong = [why for bad, why in ((seen["auto"] != "1", "AutoAdminLogon is off"), (seen["mine"] is not True, "another account is set"),
                                  (seen["counted"] is not False, "AutoLogonCount ends it")) if bad]
    if wrong:
        login.append(_need("login", f"Windows does not log on to this account by itself ({', '.join(wrong)}); {_BY_HAND}, with Autologon of Sysinternals"))
    if seen["notice"] is not False:
        login.append(_need("login", "a legal notice waits for a click at each logon: LegalNoticeCaption or LegalNoticeText is set"))
    # Whatever the owner accepts about the login, this one is a password that every account can read.
    if seen["clear"] is not False:
        found.append(_need("login", "Winlogon holds a password in clear: delete its value DefaultPassword, since Autologon keeps the password as a secret"))
    return found, login


def _linux(run: Run, user: str) -> tuple[list[Missing], list[Missing]]:
    found = []
    awake = [t for t in _TARGETS if run(["systemctl", "is-enabled", t], _TIMEOUT_S).out.strip() != "masked"]
    if awake:
        found.append(_need("sleep", f"systemd can start {', '.join(awake)}", ["sudo", "-n", "systemctl", "mask", *awake], elevated=True))
    for schema, key, right, value in ((_SESSION, "idle-delay", "uint32 0", "0"), (_SAVER, "lock-enabled", "false", "false")):
        call = run(["gsettings", "get", schema, key], _TIMEOUT_S)
        if call.code != 0:
            found.append(_need("lock", f"{key} of the desktop cannot be read: {call.why}"))
        elif call.out.strip() != right:
            found.append(_need("lock", f"{key} of the desktop is {call.out.strip()}", ["gsettings", "set", schema, key, value]))
    call, held = run(["cat", _GDM], _TIMEOUT_S), configparser.ConfigParser(strict=False, interpolation=None)
    try:
        held.read_string(call.out if call.code == 0 else "")
        right = held.getboolean("daemon", "AutomaticLoginEnable", fallback=False) and held.get("daemon", "AutomaticLogin", fallback="") == user
    except (configparser.Error, ValueError):
        right = False
    return found, [] if right else [_need("login", f"the desktop does not log in to this account by itself; set AutomaticLoginEnable and "
                                                   f"AutomaticLogin in [daemon] of {_GDM}")]


def _macos(run: Run, user: str) -> tuple[list[Missing], list[Missing]]:
    found, call = [], run(["pmset", "-g", "custom"], _TIMEOUT_S)
    mains = re.split(r"^\S", call.out.partition("AC Power:\n")[2], maxsplit=1, flags=re.MULTILINE)[0]
    held = dict(re.findall(r"^\s+(\w+)\s+(\d+)\b", mains, re.MULTILINE))
    if call.code != 0 or "sleep" not in held or "displaysleep" not in held:
        found.append(_need("sleep", f"the settings on mains power cannot be read {call.why}".strip()))
    else:
        # A laptop has no `autorestart`, and then there is nothing to set.
        wrong = [(k, v) for k, v in (("sleep", "0"), ("displaysleep", "0"), ("autorestart", "1")) if held.get(k, v) != v]
        if wrong:
            found.append(_need("sleep", f"on mains power {', '.join(f'{k} is {held[k]}' for k, _ in wrong)}",
                               ["sudo", "-n", "pmset", "-c", *(part for row in wrong for part in row)], elevated=True))
    if run(["defaults", "-currentHost", "read", "com.apple.screensaver", "idleTime"], _TIMEOUT_S).out.strip() != "0":
        found.append(_need("lock", "the screen saver of this account can start",
                           ["defaults", "-currentHost", "write", "com.apple.screensaver", "idleTime", "-int", "0"]))
    auto = run(["defaults", "read", "/Library/Preferences/com.apple.loginwindow", "autoLoginUser"], _TIMEOUT_S)
    # FileVault asks for a password at each start, whatever that setting says.
    open_ = run(["fdesetup", "status"], _TIMEOUT_S).out.strip().startswith("FileVault is Off")
    return found, [] if auto.out.strip() == user and open_ else [
        _need("login", f"macOS does not log in to this account by itself; {_BY_HAND}, and FileVault refuses it")]


def needs(run: Run, platform: str, login_by_hand: bool = False, user: Callable[[], str] = getpass.getuser) -> list[Missing]:
    """`login_by_hand`: the owner accepts that this host waits for a person after a power cut."""
    if platform in ("windows", "wsl"):
        found, login = _windows(run)
    else:
        found, login = (_linux if platform == "linux" else _macos)(run, user())
    left = found + ([] if login_by_hand else login)
    if platform != "wsl":
        return left
    return [Missing(m.tool, f"{m.why}; run setup of the Windows host of this machine", [], False, True) for m in left]
