"""One thing of the work, whole: a host, an item, what is blocked, or what a range of commits owes."""

from __future__ import annotations

import re
from dataclasses import asdict
from pathlib import Path

from commands import screen, work
from commands.clones import name_of
from commands.screen import Answer
from gates.findings import findings, still_open
from ledger import gitcmd
from obligations.named import whole
from verify.records import in_order

_REPO = re.compile(r"\A([A-Za-z0-9_][A-Za-z0-9_.-]*/)?[A-Za-z0-9_][A-Za-z0-9_.-]*\Z")

_GIT_S = 60
_WHY_SHOWN = 100                 # of one report: an answer of git can fill a phone. `--json` has it whole


def _wrapped(lines: list[str]) -> list[str]:
    return [part for line in lines for part in screen.wrap(line)]


def _failed(why: str) -> Answer:
    return Answer(_wrapped([why]), {"error": why}, 1)


def item_words(w: work.Work) -> tuple[str, str]:
    """What it is, and how it is."""
    age = f" {screen.ago(w.age_s)}" if w.state == "blocked" and w.age_s is not None else ""
    return f"{name_of(w.repo).removeprefix('vadgr-')} {w.minor}", f"{w.state}{age}"


def item_line(w: work.Work) -> str:
    return " ".join(item_words(w))


def _answer(status, lines: list[str], facts: dict) -> Answer:
    """With no valid host map nobody can say what the hosts owe, so it is no success."""
    no_map = status.hosts is None
    return Answer(_wrapped(lines + ["no valid host map"] * no_map), facts, int(no_map))


def owed_line(rows: list[work.Owed]) -> str:
    """Of one host, item and platform."""
    said = [f"{o.left} cell{'' if o.left == 1 else 's'}" if o.what == "cells" else o.what for o in rows]
    return f"owes: {screen.short(rows[0].host)} {', '.join(said)} {name_of(rows[0].repo).removeprefix('vadgr-')}"


def owed_rows(owed: list[work.Owed]) -> list[list[work.Owed]]:
    rows: dict[tuple, list[work.Owed]] = {}
    for o in owed:
        if o.left:
            rows.setdefault((o.host, o.item, o.platform), []).append(o)
    return list(rows.values())


def told_head(t: dict) -> str:
    return f"{t['condition']} {screen.ago(t['age_s']) if t['age_s'] is not None else '?'}"


def _told_line(t: dict) -> str:
    why = " ".join(t["why"].split())
    return f"{told_head(t)}: {why if len(why) <= _WHY_SHOWN else why[:_WHY_SHOWN] + '...'}"


def _host(status, h) -> Answer:
    holds, owed = [w for w in status.works if w.host == h.host_id], [o for o in status.owed if o.host == h.host_id]
    stops, spent = status.stops_of.get(h.host_id, []), status.spent_of.get(h.host_id)
    reports, end = status.told_of.get(h.host_id, []), status.end_of.get(h.host_id)
    lines = [h.line(), *stops, *map(_told_line, reports)]
    lines += [_told_line({**end, "condition": "last end"})] if end else []
    lines += [f"spend ${spent[1]:.0f}/${spent[2]:.0f} on {spent[0]}"] if spent else []
    lines += [f"holds {w.item}: {item_line(w)}" for w in holds]
    lines += [f"{owed_line(rows)} ({rows[0].item})" for rows in owed_rows(owed)]
    return _answer(status, lines, {"host": asdict(h), "stops": stops, "spend": spent, "holds": [asdict(w) for w in holds],
                                   "owed": [asdict(o) for o in owed], "told": reports, "last_end": end})


def _gates(records, w: work.Work) -> list[dict]:
    """The newest answer of each gate and host on the head of that item, when it is no pass."""
    newest = {(r.body.get("gate"), r.host): r.body for r in in_order([r for r in records if r.kind == "gate" and not r.opaque])
              if isinstance(r.body.get("gate"), str) and (r.body.get("item"), r.body.get("epoch"), r.body.get("head")) == (w.item, w.epoch, w.head)}
    return [{"gate": gate, "host": host, "result": str(b.get("result")), "why": str(b.get("why") or "")}
            for (gate, host), b in newest.items() if b.get("result") != "pass"]


def _item(view, status, name: str) -> Answer:
    records = view.all_records()
    try:
        w = work.work_of(records, name, view.now())
    except ValueError:
        return _answer(status, [f"{name} unreadable"], {"item": {"item": name, "unreadable": True}})
    if w is None:
        return _answer(status, [name, "assigned and not planned yet"], {"item": {"item": name, "state": None}})
    gates, owed, said = _gates(records, w), [o for o in status.owed if o.item == name], []
    try:
        left = set(still_open(records, name))
        found = [r.body for r in findings(records, name) if r.body["finding"] in left]
    except ValueError:
        found, said = [], [f"{name} findings unreadable"]
    unread = list(dict.fromkeys([line for line in status.unreadable_owed if line.startswith(f"{name} ")] + said))
    held = f"held by {screen.short(w.host)}, epoch {w.epoch}" if w.host else f"held by nobody, epoch {w.epoch}"
    lines = [name, item_line(w), *([w.why] if w.why else []), f"iter {w.iteration}", held, *([f"head {w.head[:12]}"] if w.head else []),
             *(f"gate {g['gate']} {g['result']}: {g['why']}" for g in gates),
             *(f"finding {b['finding']}: {b['title']}" for b in found), *(owed_line(rows) for rows in owed_rows(owed)), *unread]
    return _answer(status, lines, {"item": asdict(w), "gates": gates, "findings": found, "owed": [asdict(o) for o in owed],
                                   "unreadable": unread})


def named_thing(view, status, name: str) -> Answer:
    host = next((h for h in status.hosts or [] if name in (h.host_id, screen.short(h.host_id))), None)
    there = name in work.items(view.all_records())
    if host is not None and there:
        return _failed(f"{name} is the host {host.host_id} and an item")
    if host is not None:
        return _host(status, host)
    if there:
        return _item(view, status, name)
    return _failed(f"{name} is no host and no item. Open items: {', '.join(w.item for w in status.works) or 'none'}")


def blocked(view, status) -> Answer:
    rows, cells = [w for w in status.works if w.state == "blocked"], work.blocked_cells(view.all_records())
    unread = [*status.unreadable_items, *(line for line in status.unreadable_owed if line.endswith(" cells unreadable"))]
    lines = [line for w in rows for line in (f"{w.item}: {item_line(w)}", w.why or "no reason was written")]
    lines += [f"{c.item} {c.platform} {c.cell} blocked: {c.why}" for c in cells]
    return _answer(status, lines + unread or ["nothing is blocked"],
                   {"items": [asdict(w) for w in rows], "cells": [asdict(c) for c in cells], "unreadable": unread})


def owes_in(view, repo: str, span: str, clone: Path | None) -> Answer:
    """What is recorded for the heads of that range. It computes nothing and fetches nothing."""
    if not _REPO.match(repo):
        return _failed(f"{repo} is not the name of a repository")
    clone = clone or view.clone.resolve().parent / "repos" / name_of(repo)
    if not clone.is_dir():
        return _failed(f"there is no clone at {clone}; name one with --repo-clone")
    try:
        heads = set(gitcmd.run(clone, "rev-list", "--end-of-options", span, "--", timeout=_GIT_S).stdout.split())
    except (gitcmd.GitError, OSError) as exc:
        return _failed(str(exc))
    found, unread = [], []
    for r in in_order([r for r in view.all_records() if r.kind == "obligation"]):
        try:
            whole(r)
        except ValueError:
            unread.append(f"owes: {screen.short(str(r.host))} unreadable")
            continue
        if r.body["head"] in heads and repo in (r.body["repo"], name_of(r.body["repo"])):
            found.append({k: r.body.get(k) for k in ("head", "host", "platform", "what", "parts", "item", "why")})
    lines = [f"{b['head'][:8]} {screen.short(b['host'])} {b['platform']} {b['what']} "
             + (" ".join(b["parts"]) or "none" if b["what"] == "cells" else "") for b in found]
    unread = list(dict.fromkeys(unread))
    return Answer(_wrapped(lines + unread or ["no obligation is recorded there"]), {"obligations": found, "unreadable": unread})
