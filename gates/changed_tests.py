"""Fails when a PR changes an existing test without the approval of the repo's owner.

Compares the definitions in each test file, not its changed lines: a new test may
extend an import line, while a `skip` above an old test changes none of its lines.
"""

import ast
import copy
import json
import os
import re
import subprocess
import sys
from collections import Counter
from collections.abc import Iterator
from pathlib import Path
from typing import NamedTuple

LABEL = "test-change-approved"

# Names that pytest itself looks for, and `*`, which can define any name.
SPECIAL_NAMES = re.compile(
    r"pytest_\w+|pytestmark|collect_ignore\w*|__\w+__|(setUp|tearDown)\w*"
    r"|(setup|teardown)_(module|function|class|method)|\*"
)
SKIPS_THE_FILE = re.compile(r"\b(importorskip|allow_module_level)\b")


class Piece(NamedTuple):
    """A statement of a test file: a test, a helper, a constant or one import."""

    scope: str  # The class it belongs to, or "".
    names: tuple[str, ...]  # What it defines. Empty when it only runs.
    text: str


def git(*arguments: str) -> str:
    return subprocess.run(  # noqa: S603
        ["git", *arguments],  # noqa: S607
        stdout=subprocess.PIPE,
        encoding="utf-8",
        check=True,
    ).stdout


def class_names(module: ast.Module) -> set[str]:
    return {node.name for node in module.body if isinstance(node, ast.ClassDef)}


def function_names(node: ast.FunctionDef | ast.AsyncFunctionDef) -> Iterator[str]:
    """The function's name, and the one a `@pytest.fixture(name=...)` gives it."""
    yield node.name
    for decorator in node.decorator_list:
        match decorator:
            case ast.Call(keywords=keywords):
                for keyword in keywords:
                    match keyword:
                        case ast.keyword(
                            arg="name", value=ast.Constant(value=str(name))
                        ):
                            yield name
                        case _:
                            pass
            case _:
                pass


def target_names(targets: list[ast.expr]) -> tuple[str, ...]:
    """The variables an assignment sets, or none if it sets anything else."""
    names: list[str] = []
    for target in targets:
        parts = target.elts if isinstance(target, ast.Tuple) else [target]
        for part in parts:
            if not isinstance(part, ast.Name):
                return ()
            names.append(part.id)
    return tuple(names)


def split(
    body: list[ast.stmt], lines: list[str], split_classes: set[str], scope: str = ""
) -> Iterator[Piece]:
    """Cut a file into pieces, and the classes in `split_classes` into their members."""
    for node in body:
        match node:
            case ast.Import() | ast.ImportFrom():
                for alias in node.names:
                    name = alias.asname or alias.name.split(".")[0]
                    if isinstance(node, ast.Import):
                        one = ast.Import([alias])
                    else:
                        one = ast.ImportFrom(node.module, [alias], node.level)
                    yield Piece(scope, (name,), ast.unparse(one))
                continue
            case ast.ClassDef(name=name) if not scope and name in split_classes:
                header = copy.copy(node)
                header.body = [ast.Pass()]
                yield Piece(scope, (name,), ast.unparse(header))
                yield from split(node.body, lines, split_classes, scope=name)
                continue
            case ast.Expr(value=ast.Constant()):
                continue  # A docstring
            case ast.FunctionDef() | ast.AsyncFunctionDef():
                names = tuple(function_names(node))
            case ast.ClassDef(name=name):
                names = (name,)
            case ast.Assign(targets=targets):
                names = target_names(targets)
            case ast.AnnAssign(target=target):
                names = target_names([target])
            case _:
                names = ()
        decorators: list[ast.expr] = getattr(node, "decorator_list", [])
        start = min([node.lineno, *(d.lineno for d in decorators)])
        text = "\n".join(lines[start - 1 : node.end_lineno])
        if isinstance(node, ast.Assign | ast.AnnAssign) and SKIPS_THE_FILE.search(text):
            names = ()
        yield Piece(scope, names, text)


def used_names(module: ast.Module) -> set[str]:
    """Names a file takes from its top level or from pytest, not local variables."""
    names = [node for node in ast.walk(module) if isinstance(node, ast.Name)]
    variables = {name.id for name in names if isinstance(name.ctx, ast.Store)}
    return {name.id for name in names} - variables | requested_names(module)


def requested_names(module: ast.Module) -> set[str]:
    """Names that can ask pytest for a fixture: arguments, and text in a marker."""
    requested: set[str] = set()
    for node in ast.walk(module):
        match node:
            case ast.arg(arg=name) | ast.Constant(value=str(name)):
                requested.add(name)
            case _:
                pass
    return requested


def compare(old: str, new: str, requested: set[str]) -> Iterator[str]:
    """Name each piece whose change can alter what the existing tests check.

    `requested` is what other files can ask this one for.
    """
    old_module, new_module = ast.parse(old), ast.parse(new)
    shared = class_names(old_module) & class_names(new_module)
    before = Counter(split(old_module.body, old.split("\n"), shared))
    after = Counter(split(new_module.body, new.split("\n"), shared))

    used = used_names(old_module) | requested

    for piece in before - after:
        yield f"{describe(piece)}: changed, renamed or deleted"

    defined = {(piece.scope, name) for piece in before for name in piece.names}
    for piece in after - before:
        # A method replaces only what its own class has, but a fixture is found by name.
        replaces_used = not piece.scope or "fixture" in piece.text
        if (
            not piece.names
            or any((piece.scope, name) in defined for name in piece.names)
            or (replaces_used and not used.isdisjoint(piece.names))
            or any(SPECIAL_NAMES.fullmatch(name) for name in piece.names)
            or "autouse" in piece.text
        ):
            yield f"{describe(piece)}: added, but can affect existing tests"


def describe(piece: Piece) -> str:
    names = ", ".join(piece.names) or piece.text.strip().split("\n")[0]
    return f"{piece.scope}.{names}" if piece.scope else names


def compare_file(base: str, status: str, path: str) -> Iterator[str]:
    name = Path(path).name
    if status == "A" and (not name.endswith(".py") or name.startswith("test_")):
        return  # New tests and data affect only themselves, unlike a new helper.
    if status not in "AM" or not name.endswith(".py"):
        yield f"{path}: changed, renamed or deleted"
        return

    try:
        old = git("show", f"{base}:{path}") if status == "M" else ""
        requested: set[str] = set()
        if name == "conftest.py":  # Every test file can use its fixtures.
            files = git("ls-tree", "-r", "--name-only", "-z", base, "tests")
            for user in files.split("\0"):
                if user.endswith(".py"):
                    source = git("show", f"{base}:{user}")
                    requested |= requested_names(ast.parse(source))
        for change in compare(old, git("show", f"HEAD:{path}"), requested):
            yield f"{path}::{change}"
    except (SyntaxError, ValueError):
        yield f"{path}: can't be read as Python"


def needing_approval() -> Iterator[str]:
    """Name every change to an existing test since the branch left `origin/main`."""
    base = git("merge-base", "origin/main", "HEAD").strip()
    # Without renames, a moved file is a deleted one and a new one.
    options = ("--name-status", "--no-renames", "-z")
    diff = git("diff", *options, base, "HEAD", "--", "tests", "conftest.py")
    fields = diff.split("\0")[:-1]
    for status, path in zip(fields[::2], fields[1::2], strict=True):
        yield from compare_file(base, status, path)


def approved(label_events: Path) -> bool:
    """Whether the label is on the PR now and the repo's owner put it there.

    The PR's list of labels doesn't say who applied them, so this reads its history:
    GitHub's issue events, one JSON object per line.
    """
    events = [json.loads(line) for line in label_events.read_text().split("\n") if line]
    about_label = [
        event
        for event in events
        if event["event"] in ("labeled", "unlabeled")
        and event["label"]["name"] == LABEL
    ]
    if not about_label:
        return False
    # GitHub doesn't document the order of the list. IDs only go up.
    last = max(about_label, key=lambda event: event["id"])
    if last["event"] != "labeled" or last["actor"] is None:  # None: account deleted.
        return False
    return bool(last["actor"]["login"] == os.environ["GITHUB_REPOSITORY_OWNER"])


def main() -> int:
    needing = list(needing_approval())
    if not needing:
        print("Changed tests: no existing test changed")
        return 0
    print("\n".join(needing))
    label_events = os.environ.get("LABEL_EVENTS")
    if label_events is None:
        # Not on a PR, so there is nothing to approve yet.
        print(
            f"Changed tests: the PR will need the label {LABEL} from the repo's owner"
        )
        return 0
    if approved(Path(label_events)):
        print("Changed tests: approved by the repo's owner")
        return 0
    # "::error::" makes GitHub show the line on the PR's checks page.
    print(
        f"::error::Existing tests changed. The repo's owner must apply {LABEL}, "
        "and nobody else's label counts."
    )
    return 1


if __name__ == "__main__":
    sys.exit(main())
