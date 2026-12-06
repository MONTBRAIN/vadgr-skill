"""What a start of the supervisor needs while the ledger clone itself may be torn."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from pathlib import Path, PureWindowsPath

from supervisor.state import State

CONFIG = "config"


@dataclass(frozen=True)
class Clone:
    path: str                    # under the home
    origin: str
    upstream: str | None


@dataclass(frozen=True)
class Config:
    """What a start needs while the ledger clone itself may be torn."""
    ledger_url: str
    control_branch: str
    clones: list[Clone]
    home_repo: str = ""          # where an escalation is an issue
    store_url: str = ""          # the snapshot store


def write_config(home: Path, config: Config) -> None:
    State(home).write(CONFIG, {"schema": 1, **asdict(config)})


def _under_home(path: str) -> bool:
    pure = PureWindowsPath(path)
    return bool(path) and not pure.drive and not pure.root and ".." not in pure.parts


def read_config(home: Path) -> Config | None:
    obj = State(home).read(CONFIG)
    try:
        if obj["schema"] != 1 or not isinstance(obj["clones"], list):
            return None
        config = Config(obj["ledger_url"], obj["control_branch"], [Clone(**c) for c in obj["clones"]],
                        obj["home_repo"], obj["store_url"])
    except (KeyError, TypeError):
        return None
    texts = [config.ledger_url, config.control_branch, config.home_repo, config.store_url, *(t for c in config.clones for t in (c.path, c.origin))]
    if not all(isinstance(t, str) for t in texts):
        return None
    if not all(isinstance(c.upstream, (str, type(None))) and _under_home(c.path) for c in config.clones):
        return None
    return config
