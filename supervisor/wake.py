"""The host that holds an item wakes the verifying workflow of the documents repository when there is
something for it: an item that is ready, and each run that ends during a release. A wake-up carries
nothing, and the schedule of that workflow is the fallback, so each is asked for once."""

from __future__ import annotations

import re
from concurrent.futures import Future
from typing import Any, Callable

from ledger.records import Record
from obligations.named import by_item
from oracle.answers import body
from supervisor.oracle_reading import in_background
from supervisor.state import State
from verify.cells import holder
from verify.records import Item, current

FILE, WOKEN, _TIMEOUT_S = "verify.yml", "woken", 60
_TAG = re.compile(r"v\d")


def held(records: list[Record], host_id: str) -> list[Item]:
    """The items that this host holds, as they stand."""
    of, out = by_item(records), []
    for name in sorted({r.body["item"] for r in records if r.kind == "assignment" and not r.opaque and isinstance(r.body.get("item"), str)}):
        try:
            item = current(of(name), name)
        except ValueError:
            continue                     # the tick says what is wrong with it
        if item is not None and holder(records, name, item.epoch) == host_id:
            out.append(item)
    return out


class Wake:
    def __init__(self, state: State, api: Any, *, host_id: str, docs: str, records: Callable[[], list[Record]],
                 halted: Callable[[], Any], run: Callable, interval_s: float, monotonic: Callable[[], float],
                 start: Callable[[Callable[[], Any]], Future] = in_background):
        self._state, self._api, self._host, self._docs, self._records = state, api, host_id, docs, records
        self._halted, self._run, self.interval_s, self._monotonic, self._start = halted, run, interval_s, monotonic, start
        self._flight: Future | None = None
        self._due: float | None = None

    def step(self) -> None:
        """A look that fails is made again at the next interval, and the verifying stall limit tells of a job
        that does not run."""
        now = self._monotonic()
        if self._due is not None and now < self._due or self._flight is not None and not self._flight.done():
            return
        self._due = now + self.interval_s
        items = [i for i in held(self._records(), self._host) if i.state in ("ready", "merged")]
        if items and self._halted() is None:
            self._flight = self._start(lambda: self._look(items))

    def _look(self, items: list[Item]) -> None:
        before = (self._state.read(WOKEN) or {}).get("of")
        before = before if isinstance(before, dict) else {}
        new = {i.item: f"{i.state} {i.head} {self._last_run(i.repo) if i.state == 'merged' else ''}".strip() for i in items}
        if all(before.get(name) == seen for name, seen in new.items()):
            return
        branch = body(self._api, f"repos/{self._docs}")["default_branch"]
        self._state.write(WOKEN, {"schema": 1, "of": new})         # before it, since a second one is the only harm
        self._run(["gh", "api", "-X", "POST", f"repos/{self._docs}/actions/workflows/{FILE}/dispatches", "-f", f"ref={branch}"], _TIMEOUT_S)

    def _last_run(self, repo: str) -> str:
        """When the last candidate or release ended, the only runs that the job waits for."""
        runs = body(self._api, f"repos/{repo}/actions/runs?status=completed&per_page=100")["workflow_runs"]
        return max((r["updated_at"] for r in runs if r["event"] == "workflow_dispatch"
                    or r["event"] == "push" and _TAG.match(str(r["head_branch"]))), default="")
