"""The shapes of a credential, for the review's reasons. `scripts/secret_patterns.py` holds the same
ones: its scan runs from its own folder and cannot import this module, so a test holds the two equal."""

from __future__ import annotations

import re

PATTERNS = {
    "OpenAI or Anthropic API key": re.compile(
        rb"sk-((proj|svcacct|admin|ant)-[A-Za-z0-9_-]{16,}|[A-Za-z0-9_-]{32,})"
    ),
    "Google API key": re.compile(rb"AIza[0-9A-Za-z_-]{30,}"),
    # OAuth access and identity tokens are the credential this daemon mints at
    # runtime; they never appear in an env file, so only a shape check can
    # catch one. The signature floor keeps unsigned test tokens out.
    "signed JWT": re.compile(rb"eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{20,}\.[A-Za-z0-9_-]{20,}"),
    "GitHub token": re.compile(rb"gh[pousr]_[A-Za-z0-9]{30,}"),
    "GitHub fine-grained token": re.compile(rb"github_pat_[A-Za-z0-9_]{50,}"),
    "Tailscale key": re.compile(rb"tskey-[a-z]+-[A-Za-z0-9-]{16,}"),
    "private key": re.compile(rb"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"),
}


def holds(text: str) -> bool:
    """Whether a text holds anything of a credential's shape."""
    data = text.encode("utf-8", "surrogatepass")
    return any(pattern.search(data) for pattern in PATTERNS.values())
