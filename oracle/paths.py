"""Which paths a diff names are not product source, matched from the repository root."""

from __future__ import annotations

import re

_LOCK = re.compile(r"\A(Cargo\.lock|pubspec\.lock|package-lock\.json|uv\.lock|poetry\.lock|requirements/.*\.(lock|txt))\Z")
_PIN = re.compile(r"\A(rust-toolchain|rust-toolchain\.toml|\.python-version|\.tool-versions|\.fvmrc|\.nvmrc)\Z")
_WORKFLOW = re.compile(r"\A\.github/workflows/")
_VERSION = re.compile(r"\A(Cargo\.toml|pyproject\.toml|pubspec\.yaml|package\.json|VERSION)\Z")
_TESTS = re.compile(r"\A(tests|test|integration_test|E2E)/")
_DOCS = re.compile(r"\.md\Z|\Adocs/")


def pinned(path: str) -> bool:
    """A lock file, a toolchain pin or a workflow file: a patch confined to these fixes no defect."""
    return bool(_LOCK.search(path) or _PIN.search(path) or _WORKFLOW.search(path))


def source(path: str) -> bool:
    """Product source: none of the above, no version file, no test and no document."""
    return not (pinned(path) or _VERSION.search(path) or _TESTS.search(path) or _DOCS.search(path))
