"""The host that holds an item wakes the verifying workflow of the documents repository when there is
something for it: an item that is ready, and each run that ends during a release. A wake-up carries
nothing, and the schedule of that workflow is the fallback, so each is asked for once."""

from __future__ import annotations

from concurrent.futures import Future
from typing import Any, Callable

from ledger.records import Record
from obligations.named import by_item
from oracle.answers import body
from supervisor.oracle_reading import in_background
from supervisor.state import State
from verify.records import Item, current

FILE, WOKEN, _TIMEOUT_S = "verify.yml", "woken", 60


def held(records: list[Record], host_id: str) -> list[Item]:
    """The items that this host holds, as they stand."""
    newest: dict[str, dict] = {}
    for r in records:
        if r.kind == "assignment" and not r.opaque and isinstance(r.body.get("item"), str) and type(r.body.get("epoch")) is int \
                and r.body["epoch"] >= newest.get(r.body["item"], {"epoch": 0})["epoch"]:
            newest[r.body["item"]] = r.body
    of, out = by_item(records), []
    for name in sorted(n for n, body in newest.items() if body.get("host") == host_id):
        try:
            item = current(of(name), name)
        except ValueError:
            continue                     # the tick says what is wrong with it
        if item is not None and item.epoch == newest[name]["epoch"]:
            out.append(item)
    return out


class Wake:
    def __init__(self, state: State, api: Any, *, host_id: str, docs: Callable[[], str], records: Callable[[], list[Record]],
                 halted: Callable[[], Any], run: Callable, interval_s: float, monotonic: Callable[[], float],
                 start: Callable[[Callable[[], Any]], Future] = in_background):
        self._state, self._api, self._host, self._docs, self._records = state, api, host_id, docs, records
        self._halted, self._run, self.interval_s, self._monotonic, self._start = halted, run, interval_s, monotonic, start
        self._flight: Future | None = None
        self._due: float | None = None

    def step(self) -> str | None:
        """Why the last look at the runs failed. A wake-up that GitHub refuses is no failure of this host."""
        if self._flight is not None:
            if not self._flight.done():
                return None
            done, self._flight = self._flight, None
            if done.exception() is not None:
                return f"no workflow can be woken: {done.exception()}"
        now = self._monotonic()
        if self._due is not None and now < self._due:
            return None
        self._due = now + self.interval_s
        items = [i for i in held(self._records(), self._host) if i.state in ("ready", "merged")]
        if items and self._halted() is None:
            docs = self._docs()
            self._flight = self._start(lambda: self._look(docs, items))
        return None

    def _look(self, docs: str, items: list[Item]) -> None:
        before = (self._state.read(WOKEN) or {}).get("of")
        before = before if isinstance(before, dict) else {}
        new = {i.item: f"{i.state} {i.head} {self._last_run(i.repo) if i.state == 'merged' else ''}".strip() for i in items}
        if all(before.get(name) == seen for name, seen in new.items()):
            return
        branch = body(self._api, f"repos/{docs}")["default_branch"]
        self._state.write(WOKEN, {"schema": 1, "of": new})         # before it, since a second one is the only harm
        self._run(["gh", "api", "-X", "POST", f"repos/{docs}/actions/workflows/{FILE}/dispatches", "-f", f"ref={branch}"], _TIMEOUT_S)

    def _last_run(self, repo: str) -> int:
        """Of a candidate or a release, and not of a pull request."""
        runs = body(self._api, f"repos/{repo}/actions/runs?status=completed&per_page=50")["workflow_runs"]
        return max((r["id"] for r in runs if r["event"] != "pull_request"), default=0)
