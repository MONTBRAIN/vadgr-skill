"""One fetch's record: every question the fetch job asked GitHub, with the status and the sha256 and
size of each answer's bytes, which the store keeps as a file named by that sha256.

`Recorder` is the fetch job's one way to ask: it is given the API module's `get`, asks each path
once per media type, counts the cap of the run and of each unit, and writes the store. A unit is one
base or one pull request read apart: past its budget it stops with `Spent`, and the record names the
pull requests it leaves not fetched whole. `read` gives the compute job a `Record` that answers only
what was asked, from the store alone, checking each hash as it opens a file. Neither imports the API
module: the job that holds the token hands its `get` to the Recorder.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, NamedTuple

from oracle.answers import listed
from verify.cells import blob as git_blob

SCHEMA = 2
REQUESTS, BYTES = 5000, 500 * 2**20       # at most this many requests and bytes per run; a retry counts too
UNIT_REQUESTS, UNIT_BYTES = 1000, 50 * 2**20     # one unit's budget
PARTS = ("base", "head")
LIMITS = ("requests", "bytes", "time", "run", "unreadable")
BLOB_MOST = 100 * 2**20                   # the largest blob body, as GitHub limits one blob
MOST = 10 * 2**20                         # one JSON body, as the API module reads it
ACCEPTS = {"json": "application/vnd.github+json", "raw": "application/vnd.github.raw+json"}

_SHA256 = re.compile(r"[0-9a-f]{64}")
_OBJECT = re.compile(r"[0-9a-f]{40}")
_TIME = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z")
_REPOSITORY = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
_RUN = ("repository", "id", "attempt", "sha", "started")


class Over(ValueError):
    """The cap is passed."""


class NotFetched(ValueError):
    """A question the record does not hold: the reading fails rather than answer it another way."""


class Spent(Exception):
    """A unit stopped at one of LIMITS. No ValueError, so no reading rule takes it for its own."""

    def __init__(self, limit: str):
        super().__init__(limit)
        self.limit = limit


class Row(NamedTuple):
    path: str
    accept: str        # "json" or "raw"
    status: int
    sha256: str
    size: int


@dataclass(frozen=True)
class Answer:
    status: int | None
    body: Any          # JSON, or bytes for a raw answer
    said: str


def _encoded(accept: str, body: Any) -> bytes:
    """A raw body as received; a JSON body as compact ASCII JSON in the order GitHub gave it."""
    if accept == "raw":
        if not isinstance(body, bytes):
            raise ValueError("a raw answer that is not bytes")
        return body
    return json.dumps(body, separators=(",", ":"), ensure_ascii=True).encode("ascii")


def _run(run: Any) -> dict:
    if (not isinstance(run, dict) or set(run) != set(_RUN) or type(run["repository"]) is not str
            or not _REPOSITORY.fullmatch(run["repository"]) or type(run["id"]) is not int or run["id"] < 0
            or type(run["attempt"]) is not int or run["attempt"] != 1 or type(run["sha"]) is not str
            or not _OBJECT.fullmatch(run["sha"]) or type(run["started"]) is not str or not _TIME.fullmatch(run["started"])):
        raise ValueError("a run of another shape")
    return run


def _object(value: Any, what: str) -> str:
    if type(value) is not str or not _OBJECT.fullmatch(value):
        raise ValueError(f"{what} that is not 40 lower-case hexadecimal characters")
    return value


class Record:
    """The answers of one fetch, read from the store; every file is checked when it is opened.
    `unfetched` names each pull request not fetched whole, with its part and its limit, and `digest`
    is the sha256 the record was read under, None for one held in memory."""

    def __init__(self, store: Path, run: dict | None, skill: str | None, rows: tuple[Row, ...],
                 unfetched: dict | None = None, digest: str | None = None):
        self.store, self.run, self.skill, self.rows = Path(store), run, skill, tuple(rows)
        self.digest = digest
        self.unfetched: dict[tuple[str, int], tuple[str, str]] = dict(unfetched or {})
        self._by = {(r.path, r.accept): r for r in self.rows}

    def _open(self, sha256: str, size: int | None = None) -> bytes:
        if type(sha256) is not str or not _SHA256.fullmatch(sha256):
            raise ValueError("a stored file is named by a sha256")
        try:
            data = (self.store / sha256).read_bytes()
        except OSError as exc:
            raise ValueError(f"the stored file {sha256[:12]} cannot be read: {type(exc).__name__}") from None
        if hashlib.sha256(data).hexdigest() != sha256 or (size is not None and len(data) != size):
            raise ValueError(f"the stored file {sha256[:12]} does not have its hash or its size")
        return data

    def bytes(self, sha256: str) -> bytes:
        return self._open(sha256)

    def answer(self, path: str, accept: str = "json") -> Answer:
        row = self._by.get((path, accept))
        if row is None:
            raise NotFetched(f"{path} ({accept}) was not fetched")
        data = self._open(row.sha256, row.size)
        if accept == "raw":
            return Answer(row.status, data, f"GitHub answered {row.status}")
        try:
            body = json.loads(data)
        except (ValueError, RecursionError):
            raise ValueError(f"the stored answer to {path} is not JSON") from None
        return Answer(row.status, body, f"GitHub answered {row.status}")


def _row(value: Any) -> Row:
    if not isinstance(value, list) or len(value) != 5:
        raise ValueError("a row of another shape")
    path, accept, status, sha256, size = value
    if (type(path) is not str or not path or accept not in ACCEPTS or type(status) is not int
            or type(sha256) is not str or not _SHA256.fullmatch(sha256) or type(size) is not int or size < 0):
        raise ValueError("a row of another shape")
    return Row(path, accept, status, sha256, size)


def _cut(full: Any, number: Any, part: Any, limit: Any) -> tuple[tuple[str, int], tuple[str, str]]:
    """One pull request not fetched whole, by its repository and number, with fixed words only."""
    if (type(full) is not str or not _REPOSITORY.fullmatch(full) or type(number) is not int or number <= 0
            or part not in PARTS or limit not in LIMITS):
        raise ValueError("an unfetched entry of another shape")
    return (full, number), (part, limit)


def read(store: Path, digest: str) -> Record:
    """The record stored under that sha256; ValueError when a hash differs or its shape is another."""
    data = Record(store, None, None, ())._open(digest)
    try:
        doc = json.loads(data)
    except (ValueError, RecursionError):
        raise ValueError("the record is not JSON") from None
    if not isinstance(doc, dict) or set(doc) != {"schema", "run", "skill", "rows", "unfetched"}:
        raise ValueError("a record of another shape")
    if type(doc["schema"]) is not int or doc["schema"] != SCHEMA:
        raise ValueError(f"a record of schema {doc['schema']!r} is not read")
    if not isinstance(doc["rows"], list) or not isinstance(doc["unfetched"], list):
        raise ValueError("a record of another shape")
    rows = tuple(_row(r) for r in doc["rows"])
    keys = [(r.path, r.accept) for r in rows]
    if keys != sorted(set(keys)):
        raise ValueError("the rows of the record are not sorted or not each once")
    if not all(isinstance(e, list) and len(e) == 4 for e in doc["unfetched"]):
        raise ValueError("an unfetched entry of another shape")
    cuts = [_cut(*e) for e in doc["unfetched"]]
    names = [key for key, _ in cuts]
    if names != sorted(set(names)):
        raise ValueError("the unfetched entries are not sorted or not each once")
    return Record(store, _run(doc["run"]), _object(doc["skill"], "a skill commit"), rows, dict(cuts), digest)


class _Unit:
    def __init__(self, until: float):
        self.until, self.requests, self.read = until, 0, 0


class Recorder:
    """Asks GitHub through the `get` it is given, once per path and media type, and stores each
    answer's bytes; past the cap of the run it raises Over, and inside a unit it raises Spent
    instead. It is also an `oracle.answers.Answers` for the oracle's list helpers, whose every
    question it asks."""

    def __init__(self, store: Path, get: Callable[..., Any], clock: Callable[[], float] = time.monotonic):
        self.store, self._get, self.clock = Path(store), get, clock
        self.store.mkdir(parents=True, exist_ok=True)
        self.requests = 0
        self.read = 0                          # bytes of every body received
        self._answers: dict[tuple[str, str], Answer] = {}
        self._rows: dict[tuple[str, str], Row] = {}
        self._unit: _Unit | None = None
        self._unfetched: dict[tuple[str, int], tuple[str, str]] = {}

    @contextlib.contextmanager
    def unit(self, until: float):
        """One unit: its own requests and bytes, and its end at `until` on the clock."""
        if self._unit is not None:
            raise ValueError("a unit inside a unit")
        self._unit = _Unit(until)
        try:
            yield
        finally:
            self._unit = None

    def reserve(self, count: int, size: int) -> None:
        """Asks nothing: Spent when count requests or size bytes pass what is left of the unit or of
        the run, so a unit that cannot hold its blobs stops before the first."""
        unit = self._unit
        if unit is None:
            raise ValueError("a reserve outside a unit")
        if count > UNIT_REQUESTS - unit.requests:
            raise Spent("requests")
        if size > UNIT_BYTES - unit.read:
            raise Spent("bytes")
        if count > REQUESTS - self.requests or size > BYTES - self.read:
            raise Spent("run")

    def _once(self, path: str, accept: str, most: int) -> tuple[Any, bytes | None]:
        unit = self._unit
        if unit is not None:
            if self.clock() >= unit.until:
                raise Spent("time")
            if unit.requests >= UNIT_REQUESTS:
                raise Spent("requests")
            if self.requests >= REQUESTS:
                raise Spent("run")
            unit.requests += 1
        elif self.requests >= REQUESTS:
            raise Over(f"more than {REQUESTS} requests")
        self.requests += 1
        answer = self._get(path, ACCEPTS[accept], most)
        if answer.status is None:
            return answer, None
        data = _encoded(accept, answer.body)
        if unit is None:
            if self.read + len(data) > BYTES:
                raise Over(f"more than {BYTES} bytes of bodies")
        elif accept == "json":          # a blob's bytes were reserved from the listing
            if unit.read + len(data) > UNIT_BYTES:
                raise Spent("bytes")
            if self.read + len(data) > BYTES:
                raise Spent("run")
        if unit is not None:
            unit.read += len(data)
        self.read += len(data)
        return answer, data

    def ask(self, path: str, *, statuses: tuple = (200,), accept: str = "json", most: int = MOST) -> Answer:
        """GitHub's answer to one GET, asked once; no answer or a 5xx is asked once more, and then a
        status that `statuses` does not name fails the reading."""
        if accept not in ACCEPTS:
            raise ValueError("a media type the record does not hold")
        key = (path, accept)
        if key not in self._answers:
            answer, data = self._once(path, accept, most)
            if answer.status is None or 500 <= answer.status <= 599:
                answer, data = self._once(path, accept, most)
            if answer.status is None or data is None:
                raise ValueError(f"{path}: {answer.said}")
            digest = hashlib.sha256(data).hexdigest()
            stored = self.store / digest
            if not stored.exists():
                stored.write_bytes(data)
            self._rows[key] = Row(path, accept, answer.status, digest, len(data))
            self._answers[key] = Answer(answer.status, answer.body, f"GitHub answered {answer.status}")
        answer = self._answers[key]
        if answer.status not in statuses:
            raise ValueError(f"{path}: {answer.said}, which no rule of this question names")
        return answer

    def get(self, path: str) -> Answer:
        return self.ask(path)

    def git(self, repo: str, *args: str):
        raise ValueError("the fetch job runs no git")

    def blob(self, full: str, blob: str) -> bytes:
        """A file's bytes by its git blob id, refused unless they have that id."""
        data = self.ask(f"repos/{full}/git/blobs/{_object(blob, 'a blob id')}", accept="raw", most=BLOB_MOST).body
        if git_blob(data) != blob:
            raise ValueError(f"the blob {blob[:12]} of {full} has other bytes")
        return data

    def listed(self, path: str, *, until: str | None = None, by: str = "created_at") -> list[dict]:
        return listed(self, path, until=until, by=by)

    def unfetched(self, full: str, number: int, part: str, limit: str) -> None:
        """One pull request not fetched whole: which part stopped, and at which limit."""
        key, value = _cut(full, number, part, limit)
        if key in self._unfetched:
            raise ValueError(f"{full} #{number} is already not fetched whole")
        self._unfetched[key] = value

    def held(self) -> Record:
        """A record of what was asked so far, for the job's own use of the oracle's helpers."""
        return Record(self.store, None, None, tuple(self._rows[k] for k in sorted(self._rows)), self._unfetched)

    def close(self, run: dict, skill: str) -> str:
        """The record, written into the store; its sha256."""
        doc = {"schema": SCHEMA, "run": _run(run), "skill": _object(skill, "a skill commit"),
               "rows": [list(self._rows[k]) for k in sorted(self._rows)],
               "unfetched": [[*k, *self._unfetched[k]] for k in sorted(self._unfetched)]}
        data = json.dumps(doc, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii")
        digest = hashlib.sha256(data).hexdigest()
        (self.store / digest).write_bytes(data)
        return digest
