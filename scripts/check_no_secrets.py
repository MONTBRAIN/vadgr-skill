#!/usr/bin/env python3
"""Reject tracked credential files and credential-shaped repository content.

The scan itself is `scripts/secret_patterns.py`, which the secret-scan workflow runs. This command
adds `--env-file`: the exact values of a local environment file, after checking that only its owner
can read it.
"""

from __future__ import annotations

import argparse
import os
import pathlib
import re
import stat
import subprocess
import sys

import secret_patterns


SENSITIVE_NAME = re.compile(
    r"(?:KEY|TOKEN|SECRET|PASSWORD|CREDENTIAL|OPEN_?AI|GEMINI|ANTH?ROPHIC)",
    re.IGNORECASE,
)
# The target arrives in the environment rather than as an argument. PowerShell
# does not populate $args under -Command: it appends the remaining tokens to the
# command text instead, so $args[0] was always empty and this check refused every
# file it was given, whatever the real DACL was. The environment also keeps a
# path containing spaces or quotes out of the parser.
WINDOWS_ACL_TARGET_VAR = "VADGR_ACL_TARGET"
WINDOWS_ACL_CHECK = r"""
$ErrorActionPreference = "Stop"
try {
    $target = $env:VADGR_ACL_TARGET
    if (-not $target) { exit 1 }
    $acl = Get-Acl -LiteralPath $target
    # Accept the token's user or the owner Windows would assign to anything this
    # token creates. On an admin account the honest answer is the Administrators
    # group, so comparing against the user alone refuses a file the owner
    # protected correctly. The confidentiality guarantee is carried by the broad
    # SID check below, which is unchanged and does not list Administrators. This
    # mirrors what the daemon's own credential store already accepts.
    $identity = [System.Security.Principal.WindowsIdentity]::GetCurrent()
    $accepted = @($identity.User.Value, $identity.Owner.Value)
    $owner = (New-Object System.Security.Principal.NTAccount($acl.Owner)).Translate(
        [System.Security.Principal.SecurityIdentifier]
    ).Value
    if ($accepted -notcontains $owner) { exit 1 }
    $broad = @("S-1-1-0", "S-1-5-11", "S-1-5-32-545")
    foreach ($rule in $acl.Access) {
        if ($rule.AccessControlType -ne "Allow") { continue }
        $sid = $rule.IdentityReference.Translate(
            [System.Security.Principal.SecurityIdentifier]
        ).Value
        if ($broad -contains $sid) { exit 1 }
    }
} catch { exit 1 }
exit 0
"""


def load_local_secrets(path: pathlib.Path) -> list[bytes]:
    if path.is_symlink():
        raise RuntimeError("the local environment file must not be a symlink")
    info = path.stat()
    if os.name == "nt":
        acl_check = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", WINDOWS_ACL_CHECK],
            env={**os.environ, WINDOWS_ACL_TARGET_VAR: str(path)},
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        if acl_check.returncode != 0:
            raise RuntimeError("the local environment file must have an owner-only Windows DACL")
    else:
        if info.st_uid != os.getuid():
            raise RuntimeError("the local environment file must be owned by the current user")
        if stat.S_IMODE(info.st_mode) != 0o600:
            raise RuntimeError("the local environment file must have mode 0600")

    values = []
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].lstrip()
        if "=" not in line:
            continue
        name, value = line.split("=", 1)
        if not SENSITIVE_NAME.search(name):
            continue
        value = value.strip().strip("'\"")
        if len(value) >= 8:
            values.append(value.encode())
    return values


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--git-range")
    parser.add_argument("--env-file", type=pathlib.Path)
    parser.add_argument("--event-file", type=pathlib.Path)
    args = parser.parse_args()
    try:
        values = load_local_secrets(args.env_file.resolve()) if args.env_file else []
        findings = secret_patterns.scan(args.git_range, args.event_file, values)
    except (OSError, RuntimeError, subprocess.CalledProcessError) as error:
        print(f"secret check could not run: {error}", file=sys.stderr)
        return 2
    return secret_patterns.report(findings)


if __name__ == "__main__":
    raise SystemExit(main())
