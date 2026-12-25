"""
test_bricks.py — which brick (module or folder of the package) may use which others.

Uses : the source of roombalab, read and not run.

A new brick is added to ALLOWED. An import that is not in it is a decision: change the design, or
the table, on purpose.
"""

import ast
from graphlib import TopologicalSorter
from pathlib import Path

import roombalab

PACKAGE = Path(roombalab.__file__).parent
# From the innermost brick outwards. "__init__": what the package itself says, such as its version.
ALLOWED = {
    "files": set(),
    "config": set(),
    "__init__": set(),
    "health": {"config"},
    "security": {"config"},
    "anchors": {"files", "config"},
    "notify": {"config", "health"},
    "db": {"config", "anchors"},
    "labels": {"db"},
    "parser": {"health", "db"},
    "runs": {"config", "db"},
    "snapshot": {"files", "config", "anchors", "db"},
    "holds": {"db", "parser"},
    "robot": {"config", "health", "db", "parser"},
    "retention": {"files", "config", "anchors", "db", "holds"},
    "integrity": {"files", "config", "anchors", "db", "retention"},
    "server": {"config", "health", "security", "notify", "db", "labels", "parser", "runs", "snapshot", "holds", "robot", "retention", "integrity"},
}


def _imported(node: ast.AST) -> list[str]:
    """The names after the package's own, in one import: ["store"] for `from roombalab.store import x`."""
    if isinstance(node, ast.ImportFrom):
        assert not node.level, "relative import: absolute ones only"  # it would escape the check below
        first, *rest = node.module.split(".")
        return (rest[:1] or [alias.name for alias in node.names]) if first == PACKAGE.name else []
    if isinstance(node, ast.Import):
        parts = [alias.name.split(".") for alias in node.names]
        return [(rest or ["__init__"])[0] for first, *rest in parts if first == PACKAGE.name]
    return []


def _bricks() -> dict[str, set[str]]:
    """Each brick with the others it uses, imports inside functions included."""
    paths = list(PACKAGE.rglob("*.py"))
    files = [(path.relative_to(PACKAGE).parts[0].removesuffix(".py"), path) for path in paths]
    uses: dict[str, set[str]] = {brick: set() for brick, _ in files}
    for brick, path in files:
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            uses[brick] |= {n if n in uses else "__init__" for n in _imported(node)} - {brick}
    return uses


def test_each_brick_uses_only_what_it_may() -> None:
    uses = _bricks()
    assert uses.keys() == ALLOWED.keys()
    assert {brick: extra for brick in uses if (extra := uses[brick] - ALLOWED[brick])} == {}


def test_the_dependencies_go_one_way() -> None:
    TopologicalSorter(ALLOWED).prepare()  # raises CycleError on a circle
