"""The gate checks: the identifiers of each gate script, derived from its literal registries.

A gate script imports the host's code, so running one would run the pull request's code. Each
script is parsed with `ast` instead: each registry that `TABLE` names is found, checked to be a plain
literal of its shape, and evaluated with `ast.literal_eval` and nothing else. No statement of the
script runs. A registry that cannot be read this way makes the whole script unreadable.
"""

import ast

from verify.documents import Unreadable

# What GitHub gives: the conclusions of a check run and the states of a review. An allowed
# conclusion or state is derived from what it is not, so that allowing one more loses an identifier.
CONCLUSIONS = ("action_required", "cancelled", "failure", "neutral", "skipped", "stale", "startup_failure", "success",
               "timed_out")
REVIEW_STATES = ("APPROVED", "CHANGES_REQUESTED", "COMMENTED", "DISMISSED", "PENDING")

TABLE = {
    "verify/records.py": [("STATES", "value"), ("TRANSITIONS", "value")],
    "gates/items.py": [("REQUIRED", "value"), ("STEPS", "value"), ("BY_ANOTHER", "value")],
    "gates/repo.py": [("GATES", "keys"), ("CELL_GATES", "value"), ("NONE", "value"), ("PUBLIC", "value"),
                      ("_SUBJECT", "pattern"), ("_PRIVATE", "pattern"), ("_NO_CODE", "pattern"), ("_TESTS", "pattern")],
    "gates/plan.py": [("GATES", "keys"), ("_SECTIONS", "value"), ("_STANDS_IN", "pattern")],
    "gates/delivery.py": [("GATES", "keys")],
    "gates/review.py": [("QUESTIONS", "value")],
    "verify/mode.py": [("FIVE", "value"), ("_UNDECIDED", "value")],
    "verify/checks.py": [("GREEN", "value")],
}

FLAGS = frozenset({"ASCII", "DOTALL", "IGNORECASE", "MULTILINE", "VERBOSE"})
# The only attributes of a value or keys registry the script may read: methods that do not change it.
READS = frozenset({"get", "items", "keys", "values", "count", "index"})
# The only attributes of re a module with a pattern registry may read.
RE_NAMES = frozenset({"compile", "escape", "findall", "finditer", "fullmatch", "match", "search", "split", "sub",
                      "subn", "Pattern", "Match"}) | FLAGS


def derive(path: str, text: str) -> set[tuple[str, ...]]:
    """The identifiers of one gate script, each `("gate", path, ...)`; none for a path outside TABLE."""
    wanted = TABLE.get(path)
    if wanted is None:
        return set()
    try:
        try:
            module = ast.parse(text)
        except (SyntaxError, ValueError) as e:
            raise Unreadable(f"the script does not parse: {e}") from None
        if any(isinstance(n, ast.ImportFrom) and any(a.name == "*" for a in n.names) for n in ast.walk(module)):
            raise Unreadable("the script holds a star import, which can bind any name")
        bound = _bindings(module)
        parents = {child: node for node in ast.walk(module) for child in ast.iter_child_nodes(node)}
        if any(shape == "pattern" for _, shape in wanted):
            _uses_of_re(module, bound, parents)
        values = {name: _registry(module, bound, parents, name, shape) for name, shape in wanted}
        return {("gate", path, *i) for i in _DERIVE[path](values)}
    except (RecursionError, MemoryError):
        raise Unreadable("the script is nested too deep to read") from None


def _bindings(module: ast.Module) -> dict[str, list[ast.AST]]:
    """Each name that any node of the module binds, at any depth, with the nodes that bind it."""
    found: dict[str, list[ast.AST]] = {}

    def add(name: str, node: ast.AST) -> None:
        found.setdefault(name, []).append(node)

    for node in ast.walk(module):
        if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
            add(node.id, node)          # assignments, deletions, for, with, :=, comprehensions, type
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.TypeVar, ast.ParamSpec,
                               ast.TypeVarTuple)):
            add(node.name, node)
        elif isinstance(node, ast.alias):
            add(node.asname or node.name.partition(".")[0], node)
        elif isinstance(node, ast.arg):
            add(node.arg, node)
        elif isinstance(node, (ast.Global, ast.Nonlocal)):
            for name in node.names:
                add(name, node)
        elif isinstance(node, (ast.ExceptHandler, ast.MatchAs, ast.MatchStar)) and node.name:
            add(node.name, node)
        elif isinstance(node, ast.MatchMapping) and node.rest:
            add(node.rest, node)
    return found


def _binding(stmt: ast.stmt, name: str) -> ast.expr | None:
    """The value that one top level statement binds to the name alone, or None."""
    if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1:
        target = stmt.targets[0]
        if isinstance(target, ast.Name) and target.id == name:
            return stmt.value
    if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name) and stmt.target.id == name:
        return stmt.value
    return None


def _registry(module: ast.Module, bound: dict[str, list[ast.AST]], parents: dict, name: str, shape: str):
    statements = [(stmt, value) for stmt in module.body if (value := _binding(stmt, name)) is not None]
    if not statements:
        raise Unreadable(f"{name} is not bound by one top level assignment")
    if len(statements) > 1:
        raise Unreadable(f"{name} is bound twice")
    stmt, node = statements[0]
    target = stmt.targets[0] if isinstance(stmt, ast.Assign) else stmt.target
    if [n for n in bound.get(name, []) if n is not target]:
        raise Unreadable(f"{name} is bound again")
    for n in ast.walk(module):
        if isinstance(n, ast.Subscript) and isinstance(n.ctx, (ast.Store, ast.Del)) and _is(n.value, name):
            raise Unreadable(f"{name} is changed through a subscript")
        if (shape != "pattern" and isinstance(n, ast.Attribute) and _is(n.value, name)
                and not (n.attr in READS and isinstance(call := parents.get(n), ast.Call) and call.func is n)):
            raise Unreadable(f"{name}.{n.attr}: only a call of {', '.join(sorted(READS))} may use it")
    if shape == "value":
        if not _plain(node, top=True):
            raise Unreadable(f"{name} is not a plain literal")
        return ast.literal_eval(node)
    if shape == "keys":
        if not isinstance(node, ast.Dict) or not all(isinstance(k, ast.Constant) and type(k.value) is str
                                                     for k in node.keys):
            raise Unreadable(f"{name} is not a mapping display of plain strings")
        return tuple(k.value for k in node.keys)
    return _pattern(name, node)


def _is(node: ast.AST, name: str) -> bool:
    return isinstance(node, ast.Name) and node.id == name


def _plain(node: ast.AST, top: bool) -> bool:
    """A literal of strings, bytes, numbers, True, False and None; only the outer container may change."""
    if isinstance(node, ast.Constant):
        return node.value is not Ellipsis
    if isinstance(node, ast.UnaryOp):
        return (isinstance(node.op, (ast.UAdd, ast.USub)) and isinstance(node.operand, ast.Constant)
                and type(node.operand.value) in (int, float, complex))
    if isinstance(node, ast.Tuple) or (top and isinstance(node, (ast.List, ast.Set))):
        return all(_plain(e, top=False) for e in node.elts)
    if top and isinstance(node, ast.Dict):
        return all(k is not None and _plain(k, top=False) for k in node.keys) and all(
            _plain(v, top=False) for v in node.values)
    return False


def _uses_of_re(module: ast.Module, bound: dict[str, list[ast.AST]], parents: dict) -> None:
    """In a module with a pattern registry: re is bound only by one top level import, and only read."""
    imports = [a for stmt in module.body if isinstance(stmt, ast.Import) for a in stmt.names
               if a.name == "re" and a.asname is None]
    if len(imports) != 1 or bound.get("re") != imports:
        raise Unreadable("the name re must be bound only by one top level import re")
    for use in ast.walk(module):
        if _is(use, "re") and not _reads_re(use, parents):
            raise Unreadable(f"the name re is used other than to read one of {', '.join(sorted(RE_NAMES))}")


def _pattern(name: str, node: ast.expr) -> tuple[str, str]:
    if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "compile"
            and _is(node.func.value, "re") and not node.keywords and 1 <= len(node.args) <= 2
            and isinstance(node.args[0], ast.Constant) and type(node.args[0].value) is str):
        raise Unreadable(f"{name} is not re.compile of a plain literal string")
    flags = _flags(node.args[1]) if len(node.args) == 2 else set()
    if flags is None:
        raise Unreadable(f"{name} has a flag outside {', '.join(sorted(FLAGS))}")
    return node.args[0].value, "|".join(sorted(flags))


def _reads_re(use: ast.Name, parents: dict) -> bool:
    """Whether a use of the name re reads one allowed attribute, with no attribute of that read in turn
    and no subscript of it changed."""
    read = parents.get(use)
    if not (isinstance(read, ast.Attribute) and read.value is use and isinstance(read.ctx, ast.Load)
            and read.attr in RE_NAMES):
        return False
    after = parents.get(read)
    if isinstance(after, ast.Attribute) and after.value is read:
        return False
    return not (isinstance(after, ast.Subscript) and after.value is read and not isinstance(after.ctx, ast.Load))


def _flags(node: ast.expr) -> set[str] | None:
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
        left, right = _flags(node.left), _flags(node.right)
        return None if left is None or right is None else left | right
    if isinstance(node, ast.Attribute) and _is(node.value, "re") and node.attr in FLAGS:
        return {node.attr}
    return None


def _texts(value, name: str) -> list[str]:
    if isinstance(value, (tuple, list, set)) and all(type(v) is str for v in value):
        return list(value)
    raise Unreadable(f"{name} is not a collection of strings")


def _pairs(value, name: str) -> dict[tuple[str, str], object]:
    if isinstance(value, dict) and all(isinstance(k, tuple) and len(k) == 2 and all(type(p) is str for p in k)
                                       for k in value):
        return value
    raise Unreadable(f"{name} is not a mapping from pairs of strings")


def _records(v: dict) -> set[tuple[str, ...]]:
    states = _texts(v["STATES"], "STATES")
    transitions = v["TRANSITIONS"]
    if not isinstance(transitions, dict) or not all(type(k) is str for k in transitions):
        raise Unreadable("TRANSITIONS is not a mapping from states")
    joined = {(a, b) for a, to in transitions.items() for b in _texts(to, "TRANSITIONS")}
    return {("refused-move", a, b) for a in states for b in states
            if a != b and "blocked" not in (a, b) and (a, b) not in joined}


def _items(v: dict) -> set[tuple[str, ...]]:
    required = _pairs(v["REQUIRED"], "REQUIRED")
    out = {("move", a, b, gate) for (a, b), gates in required.items() for gate in _texts(gates, "REQUIRED")}
    out |= {("step", s) for s in _texts(v["STEPS"], "STEPS")}
    return out | {("by-another", gate) for gate in _texts(v["BY_ANOTHER"], "BY_ANOTHER")}


def _repo(v: dict) -> set[tuple[str, ...]]:
    cells = _pairs(v["CELL_GATES"], "CELL_GATES")
    out = {("gate", name) for name in v["GATES"]}
    out |= {("cell", gate, repo, cell) for (gate, repo), names in cells.items() for cell in _texts(names, "CELL_GATES")}
    none = _pairs(v["NONE"], "NONE")
    out |= {("not-exempt", gate, repo) for gate in {g for g, _ in cells} for repo in {r for _, r in cells}
            if (gate, repo) not in none}
    out |= {("public", repo) for repo in _texts(v["PUBLIC"], "PUBLIC")}
    return out | {("pattern", _pattern_name(name), *v[name]) for name in ("_SUBJECT", "_PRIVATE", "_NO_CODE", "_TESTS")}


def _pattern_name(name: str) -> str:
    return name.removeprefix("_").lower()


def _plan(v: dict) -> set[tuple[str, ...]]:
    return ({("gate", name) for name in v["GATES"]} | {("section", s) for s in _texts(v["_SECTIONS"], "_SECTIONS")}
            | {("pattern", "stands_in", *v["_STANDS_IN"])})


def _delivery(v: dict) -> set[tuple[str, ...]]:
    return {("gate", name) for name in v["GATES"]}


def _checks(v: dict) -> set[tuple[str, ...]]:
    green = _texts(v["GREEN"], "GREEN")
    return {("not-green", c) for c in CONCLUSIONS if c not in green}


def _review(v: dict) -> set[tuple[str, ...]]:
    questions = _pairs(v["QUESTIONS"], "QUESTIONS")
    if not all(type(text) is str for text in questions.values()):
        raise Unreadable("QUESTIONS is not a mapping to the text of each question")
    return {("question", gate, key, text) for (gate, key), text in questions.items()}


def _mode(v: dict) -> set[tuple[str, ...]]:
    if type(v["FIVE"]) is not int:
        raise Unreadable("FIVE is not a whole number")
    undecided = _texts(v["_UNDECIDED"], "_UNDECIDED")
    try:
        five = str(v["FIVE"])
    except ValueError:
        raise Unreadable("FIVE is too long to write as text") from None
    return {("successful-a-iterations", five)} | {("decides", s) for s in REVIEW_STATES if s not in undecided}


_DERIVE = {"verify/records.py": _records, "gates/items.py": _items, "gates/repo.py": _repo, "gates/plan.py": _plan,
           "gates/delivery.py": _delivery, "gates/review.py": _review, "verify/mode.py": _mode,
           "verify/checks.py": _checks}
