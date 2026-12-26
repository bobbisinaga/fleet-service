import json
import os
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

import pytest

COMMAND = Path(__file__).parents[1] / "gates" / "review_result.py"
COMMIT, OLDER_COMMIT = "a" * 40, "b" * 40
STATUSES = "repos/owner/fleet/commits/{}/statuses"
EVENTS = "repos/owner/fleet/issues/7/events"

# Answers like `gh api --paginate --jq '.[]'`: one JSON object per line. Each path has
# a list of answers, one per call, and the last one repeats. None is a failed call.
FAKE_GH = """#!{python}
import json, sys
from pathlib import Path
state = Path(__file__).with_name("answers.json")
answers = json.loads(state.read_text())
path = next(arg for arg in sys.argv if arg.startswith("repos/")).split("?")[0]
queue = answers.get(path, [[]])
answer = queue.pop(0) if len(queue) > 1 else queue[0]
state.write_text(json.dumps(answers))
if answer is None:
    sys.exit("HTTP 502")
for item in answer:
    print(json.dumps(item))
"""

type Item = dict[str, object]
type Gate = Callable[..., subprocess.CompletedProcess[str]]


@pytest.fixture
def gate(tmp_path: Path) -> Gate:
    """Run the command as the workflow does, with a `gh` that gives fixed answers."""
    gh = tmp_path / "gh"
    gh.write_text(FAKE_GH.format(python=sys.executable))
    gh.chmod(0o755)

    def run(
        *answers: list[Item] | None,
        events: list[Item] | None = None,
        commit: str = COMMIT,
        wait: int = 0,
    ) -> subprocess.CompletedProcess[str]:
        """`answers` are the commit's statuses, as each call in turn finds them.

        Without a `wait`, the command looks only once.
        """
        state = {STATUSES.format(commit): list(answers), EVENTS: [events or []]}
        (tmp_path / "answers.json").write_text(json.dumps(state))
        env = {
            "PATH": f"{tmp_path}:{os.environ['PATH']}",
            "GITHUB_REPOSITORY": "owner/fleet",
            "GITHUB_REPOSITORY_OWNER": "owner",
            "GITHUB_OUTPUT": str(tmp_path / "output"),
        }
        arguments = ["--commit", COMMIT, "--pr", "7", "--pause", "0.01"]
        arguments += ["--opened", at(1)]
        arguments += ["--wait", str(wait)]
        return subprocess.run(  # noqa: S603 - runs our own script
            [sys.executable, COMMAND, *arguments],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )

    return run


def at(minute: int) -> str:
    return f"2026-12-26T10:{minute:02}:00Z"


def status(
    description: str,
    minute: int = 10,
    *,
    creator: str = "github-actions[bot]",
    context: str = "Review",
) -> Item:
    states = {"passed": "success", "blocked": "failure"}
    return {
        "id": minute,
        "context": context,
        "state": states.get(description.split(":")[0], "error"),
        "description": description,
        "created_at": at(minute),
        "creator": {"login": creator},
    }


def label(
    event: str, minute: int, actor: str = "owner", name: str = "review-overruled"
) -> Item:
    return {
        "id": minute,
        "event": event,
        "actor": {"login": actor},
        "label": {"name": name},
        "created_at": at(minute),
    }


BLOCKED = status("blocked: 1 Blocking Finding")
FAILED = status("failed: the model gave no usable answer")
NOT_REVIEWED = status("not reviewed: its branch isn't in this repo")


def test_green_when_the_review_passed(gate: Gate) -> None:
    result = gate([status("passed")])

    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize(
    ("found", "message"),
    [
        pytest.param(BLOCKED, "found a problem", id="blocked"),
        pytest.param(FAILED, "the Review failed", id="failed"),
        pytest.param(NOT_REVIEWED, "was not reviewed", id="not reviewed"),
        pytest.param(None, "is missing", id="missing"),
    ],
)
def test_red_and_says_what_happened(
    gate: Gate, tmp_path: Path, found: Item | None, message: str
) -> None:
    result = gate([found] if found else [])

    assert result.returncode == 1
    assert message in result.stdout
    # PR Readiness repeats it, so that the author needn't open a second log.
    assert message in (tmp_path / "output").read_text()


def test_waits_for_the_result(gate: Gate) -> None:
    result = gate([], None, [status("passed")], wait=60)

    assert result.returncode == 0, result.stderr


def test_a_result_for_another_commit_is_no_result(gate: Gate) -> None:
    result = gate([status("passed")], commit=OLDER_COMMIT)

    assert result.returncode == 1
    assert "is missing" in result.stdout


@pytest.mark.parametrize(
    "other",
    [
        pytest.param(status("passed", creator="someone"), id="by someone else"),
        pytest.param(status("passed", context="Other"), id="by another check"),
        pytest.param(status("passed") | {"creator": None}, id="by a deleted account"),
    ],
)
def test_only_the_factorys_own_result_counts(gate: Gate, other: Item) -> None:
    result = gate([other])

    assert result.returncode == 1
    assert "is missing" in result.stdout


def test_the_owner_can_set_the_result_from_the_command_line(gate: Gate) -> None:
    assert gate([status("passed", creator="owner")]).returncode == 0


def test_a_review_that_ran_again_replaces_the_earlier_result(gate: Gate) -> None:
    failed, passed = FAILED, status("passed", 20)

    assert gate([passed, failed]).returncode == 0
    assert gate([failed, passed]).returncode == 0


@pytest.mark.parametrize("found", [BLOCKED, FAILED, NOT_REVIEWED])
def test_the_owners_label_releases_any_result(gate: Gate, found: Item) -> None:
    result = gate([found], events=[label("labeled", 11)])

    assert result.returncode == 0, result.stdout
    assert "overruled" in result.stdout


def test_the_label_does_not_release_a_missing_result(gate: Gate) -> None:
    result = gate([], events=[label("labeled", 11)])

    assert result.returncode == 1
    assert "is missing" in result.stdout


@pytest.mark.parametrize(
    "events",
    [
        pytest.param([label("labeled", 11, actor="stranger")], id="by someone else"),
        pytest.param([label("labeled", 11) | {"actor": None}], id="deleted account"),
        pytest.param([label("labeled", 9)], id="before the result"),
        pytest.param([label("labeled", 10)], id="in the same second"),
        pytest.param([label("labeled", 11), label("unlabeled", 12)], id="removed"),
        pytest.param([label("labeled", 11, name="bug")], id="another label"),
    ],
)
def test_a_label_that_does_not_count(gate: Gate, events: list[Item]) -> None:
    result = gate([BLOCKED], events=events)

    assert result.returncode == 1
    assert "found a problem" in result.stdout


def test_after_a_new_push_the_label_must_be_applied_again(gate: Gate) -> None:
    on_the_older_commit = label("labeled", 5)
    again = [on_the_older_commit, label("unlabeled", 11), label("labeled", 12)]

    assert gate([BLOCKED], events=[on_the_older_commit]).returncode == 1
    assert gate([BLOCKED], events=again).returncode == 0


@pytest.mark.parametrize("event", ["reopened", "head_ref_force_pushed"])
def test_a_result_from_before_the_commit_came_back_does_not_count(
    gate: Gate, event: str
) -> None:
    """GitHub starts a new Review then, and the old result may be about to change."""
    came_back: Item = {"id": 11, "event": event, "created_at": at(11)}
    labelled = [label("labeled", 12), came_back]

    old = gate([status("passed")], events=[came_back])
    old_with_label = gate([BLOCKED], events=labelled)
    new = gate(
        [status("passed")],
        [status("passed"), status("blocked: 1 Blocking Finding", 13)],
        events=labelled,
        wait=60,
    )

    assert "is missing" in old.stdout
    assert "is missing" in old_with_label.stdout
    assert "found a problem" in new.stdout


def test_a_pr_does_not_inherit_a_result_from_before_it_was_opened(gate: Gate) -> None:
    result = gate([status("passed", 0)])

    assert result.returncode == 1
    assert "is missing" in result.stdout
