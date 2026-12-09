"""The fetch job's record as answers: the oracle's and the gates' questions answered from what the
fetch job stored, and each tree the record holds as the files of a commit.

`Replay` is an `oracle.answers.Answers`. A GET is answered by its exact path, and a release by its
tag from the release list. A git question of the oracle's ten shapes is answered from the history,
the tags and the tree listings the fetch job read: the history is every commit of the commit lists,
so a commit outside them does not exist here. A question the record does not hold raises
NotFetched and a git question of another shape raises ValueError; nothing here asks."""

from __future__ import annotations

import hashlib
import re
from typing import Any, NamedTuple

from oracle.answers import Run, listed
from oracle.signals import Repo
from verify.cells import blob as git_blob
from verify.closure import File
from verify.record import Answer, NotFetched, Record

_EMPTY_TREE = hashlib.sha1(b"tree 0\x00").hexdigest()     # git's empty tree
_OBJECT = re.compile(r"[0-9a-f]{40}")
_PREFIX = re.compile(r"([0-9a-f]{7,40})\^\{commit\}")
_TIME = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z")
_RELEASE = re.compile(r"repos/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/releases/tags/([^/?&]+)")
_LOG = ("log", "--first-parent", "--reverse", "--format=%H%x00%cI%x00%P")
_TAGS = "--format=%(refname)%00%(objectname)%00%(*objectname)"
_KINDS = ("blob", "tree", "commit")


class Commit(NamedTuple):
    parents: tuple[str, ...]
    date: str              # GitHub's, UTC with Z, as git prints a committer in UTC
    message: str
    tree: str


class _Plain:
    """The record as answers to GETs alone, for the oracle's list helper."""

    def __init__(self, record: Record):
        self.record = record

    def get(self, path: str) -> Answer:
        return self.record.answer(path)


def _object(value: Any) -> str:
    if type(value) is not str or not _OBJECT.fullmatch(value):
        raise ValueError("an object id that is not 40 lower-case hexadecimal characters")
    return value


def _ok(answer: Answer, path: str) -> Any:
    if answer.status != 200:
        raise ValueError(f"{path}: {answer.said}")
    return answer.body


def history(record: Record, full: str) -> dict[str, Commit]:
    """Every commit of the record's commit lists of that repository, with its parents, its date,
    its message and its tree id."""
    found: dict[str, Commit] = {}
    prefix = f"repos/{full}/commits?sha="
    for row in record.rows:
        if row.accept != "json" or not row.path.startswith(prefix):
            continue
        page = _ok(record.answer(row.path), row.path)
        if not isinstance(page, list):
            raise ValueError(f"{row.path} cannot be read")
        for one in page:
            commit = one.get("commit") if isinstance(one, dict) else None
            parents = one.get("parents") if isinstance(one, dict) else None
            if (not isinstance(commit, dict) or not isinstance(parents, list) or not isinstance(commit.get("message"), str)
                    or not isinstance(commit.get("committer"), dict) or not isinstance(commit.get("tree"), dict)
                    or not all(isinstance(p, dict) for p in parents)
                    or type(commit["committer"].get("date")) is not str or not _TIME.fullmatch(commit["committer"]["date"])):
                raise ValueError(f"a commit of {row.path} cannot be read")
            found[_object(one.get("sha"))] = Commit(tuple(_object(p.get("sha")) for p in parents),
                                                      commit["committer"]["date"], commit["message"],
                                                      _object(commit["tree"].get("sha")))
    return found


def _tree_of(record: Record, full: str, commit: str, known_history: dict | None = None) -> str:
    """A commit's tree id: from its own commit answer, or from its row of a commit list."""
    path = f"repos/{full}/git/commits/{commit}"
    try:
        body = _ok(record.answer(path), path)
    except NotFetched:
        known = (known_history if known_history is not None else history(record, full)).get(commit)
        if known is None:
            raise NotFetched(f"the tree of {commit[:12]} of {full} was not fetched") from None
        return known.tree
    tree = body.get("tree") if isinstance(body, dict) else None
    return _object(tree.get("sha") if isinstance(tree, dict) else None)


def listing(body: Any, what: str) -> list[tuple[str, str, str, str, int | None]]:
    """(path, mode, type, id, size) of each entry of a recursive tree listing's answer, trees
    included; size is None for a tree or a submodule. A listing GitHub marks truncated, or a blob
    entry without a whole size of 0 or more, fails the reading."""
    if not isinstance(body, dict) or body.get("truncated") is not False or not isinstance(body.get("tree"), list):
        raise ValueError(f"{what} is not whole")
    out = []
    for e in body["tree"]:
        if (not isinstance(e, dict) or type(e.get("path")) is not str or not e["path"] or type(e.get("mode")) is not str
                or e.get("type") not in _KINDS):
            raise ValueError(f"an entry of {what} cannot be read")
        size = None
        if e["type"] == "blob":
            size = e.get("size")
            if type(size) is not int or size < 0:
                raise ValueError(f"a blob of {what} has no size")
        out.append((e["path"], e["mode"], e["type"], _object(e.get("sha")), size))
    return out


def _entries(record: Record, full: str, tree: str) -> list[tuple[str, str, str, str, int | None]]:
    if tree == _EMPTY_TREE:
        return []
    path = f"repos/{full}/git/trees/{tree}?recursive=1"
    return listing(_ok(record.answer(path), path), f"the tree {tree[:12]} of {full}")


def _bytes_order(path: str) -> bytes:
    return path.encode("utf-8", "surrogateescape")


def _files(record: Record, full: str, commit: str) -> list[tuple[str, str, str, str, int | None]]:
    """The entries of a commit's tree that are no tree, in the byte order of their paths."""
    return sorted((e for e in _entries(record, full, _tree_of(record, full, commit)) if e[2] != "tree"),
                  key=lambda e: _bytes_order(e[0]))


def manifest(record: Record, full: str, commit: str) -> dict[str, File]:
    """Each file of the commit by its path, with its mode, its bytes when the fetch job read them
    and its blob id; a submodule and a file whose blob was not read have data None."""
    out = {}
    for path, mode, kind, sha, _ in _files(record, full, commit):
        data = None
        if kind == "blob":
            try:
                answer = record.answer(f"repos/{full}/git/blobs/{sha}", "raw")
            except NotFetched:
                answer = None
            if answer is not None and answer.status == 200:
                if git_blob(answer.body) != sha:
                    raise ValueError(f"the stored blob {sha[:12]} of {full} has other bytes")
                data = answer.body
        out[path] = File(mode, data, sha)
    return out


def rows(record: Record, full: str, commit: str) -> list[str]:
    """The commit's files as `git ls-tree -r -z` prints them, for `verify.cells.qualified`."""
    return [f"{mode} {kind} {sha}\t{path}" for path, mode, kind, sha, _ in _files(record, full, commit)]


class Replay:
    """`oracle.answers.Answers` over a record, for the products it is given."""

    def __init__(self, record: Record, products: list[Repo]):
        self.record = record
        self.products = {p.name: p for p in products}
        self._histories: dict[str, dict[str, Commit]] = {}

    # -- GitHub ---------------------------------------------------------------------------------

    def get(self, path: str) -> Answer:
        release = _RELEASE.fullmatch(path)
        if release is None:
            return self.record.answer(path)
        full, tag = release.groups()
        for row in listed(_Plain(self.record), f"repos/{full}/releases?"):
            if row.get("tag_name") == tag and row.get("draft") is False:
                return Answer(200, row, "GitHub answered 200")
        return Answer(404, {"message": "Not Found"}, "GitHub answered 404")

    # -- git ------------------------------------------------------------------------------------

    def _history(self, product: Repo) -> dict[str, Commit]:
        if product.full not in self._histories:
            self._histories[product.full] = history(self.record, product.full)
        return self._histories[product.full]

    def _ref(self, product: Repo, ref: str) -> str:
        """A commit id, or the default branch's ref, which is its tip."""
        if ref == product.head:
            path = f"repos/{product.full}/git/ref/heads/{product.base}"
            body = _ok(self.record.answer(path), path)
            obj = body.get("object") if isinstance(body, dict) else None
            if not isinstance(obj, dict) or obj.get("type") != "commit":
                raise ValueError(f"{path} names no commit")
            return _object(obj.get("sha"))
        if type(ref) is str and _OBJECT.fullmatch(ref):
            return ref
        raise ValueError(f"a ref of no known shape: {ref!r}")

    def _commit(self, product: Repo, ref: str) -> tuple[str, Commit]:
        sha = self._ref(product, ref)
        known = self._history(product).get(sha)
        if known is None:
            raise NotFetched(f"the commit {sha[:12]} of {product.full} is in no commit list the fetch job read")
        return sha, known

    def _reach(self, product: Repo, ref: str, first_only: bool = False) -> list[str]:
        """The commits walked from a commit by its parents, or its first parents alone, newest first."""
        start, _ = self._commit(product, ref)
        out, seen, todo = [], set(), [start]
        while todo:
            sha = todo.pop(0)
            if sha in seen:
                if first_only:
                    raise ValueError("a first-parent line that comes back to a commit")
                continue
            seen.add(sha)
            out.append(sha)
            _, known = self._commit(product, sha)
            todo += list(known.parents[:1] if first_only else known.parents)
        return out

    def _tree(self, product: Repo, ref: str) -> dict[str, tuple[str, str]]:
        if ref == _EMPTY_TREE:
            return {}
        sha, known = self._commit(product, ref)
        return {path: (mode, obj) for path, mode, kind, obj, _ in _entries(self.record, product.full, known.tree)
                if kind != "tree"}

    def git(self, repo: str, *args: str) -> Run:
        product = self.products.get(repo)
        if product is None:
            raise ValueError(f"no product {repo!r}")
        a = tuple(args)
        if len(a) == 5 and a[:4] == _LOG:
            line = self._reach(product, a[4], first_only=True)[::-1]
            known = self._history(product)
            return Run(0, "".join(f"{s}\0{known[s].date}\0{' '.join(known[s].parents)}\n" for s in line), "")
        if len(a) == 4 and a[:3] == ("rev-parse", "--verify", "--quiet") and _PREFIX.fullmatch(a[3]):
            prefix = _PREFIX.fullmatch(a[3]).group(1)
            found = [s for s in self._history(product) if s.startswith(prefix)]
            if len(found) > 1:
                raise ValueError(f"the commit prefix {prefix} names more than one commit")
            return Run(0, found[0] + "\n", "") if found else Run(1, "", "")
        if len(a) == 4 and a[:2] == ("merge-base", "--is-ancestor"):
            older, _ = self._commit(product, a[2])
            return Run(0 if older in self._reach(product, a[3]) else 1, "", "")
        if len(a) == 6 and a[:4] == ("diff", "--name-only", "-z", "--no-renames"):
            old, new = self._tree(product, a[4]), self._tree(product, a[5])
            changed = sorted((p for p in old.keys() | new.keys() if old.get(p) != new.get(p)), key=_bytes_order)
            return Run(0, "".join(f"{p}\0" for p in changed), "")
        if len(a) == 5 and a[:4] == ("rev-list", "--parents", "-n", "1"):
            sha, known = self._commit(product, a[4])
            return Run(0, " ".join((sha, *known.parents)) + "\n", "")
        if len(a) == 2 and a[0] == "rev-list" and not a[1].startswith("-"):
            older, _, newer = a[1].partition("..")
            if newer:
                left = set(self._reach(product, older))
                found = [s for s in self._reach(product, newer) if s not in left]
            else:
                found = self._reach(product, older)
            return Run(0, "".join(f"{s}\n" for s in found), "")
        if len(a) == 4 and a[:2] == ("log", "-1") and a[2] in ("--format=%cI", "--format=%B"):
            _, known = self._commit(product, a[3])
            return Run(0, (known.date if a[2] == "--format=%cI" else known.message) + "\n", "")
        if a == ("for-each-ref", _TAGS, product.tags):
            out = []
            for tag in listed(_Plain(self.record), f"repos/{product.full}/tags?"):
                commit = tag.get("commit")
                if type(tag.get("name")) is not str or not isinstance(commit, dict):
                    raise ValueError(f"a tag of {product.full} cannot be read")
                out.append(f"{product.tags}{tag['name']}\0{_object(commit.get('sha'))}\0\n")
            return Run(0, "".join(sorted(out, key=_bytes_order)), "")
        if len(a) == 5 and a[:2] == ("ls-tree", "--name-only") and a[3] == "--":
            sha, known = self._commit(product, a[2])
            paths = {e[0] for e in _entries(self.record, product.full, known.tree)}
            return Run(0, f"{a[4]}\n" if a[4] in paths else "", "")
        raise ValueError(f"git {' '.join(a)}: a question of no shape the replay answers")


__all__ = ["Commit", "File", "Replay", "history", "listing", "manifest", "rows"]
