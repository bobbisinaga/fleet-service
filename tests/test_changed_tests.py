import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

COMMAND = Path(__file__).parents[1] / "gates" / "changed_tests.py"

EXISTING = """\
import pytest
from shop import buy

PRICE = 3


class TestRefund:
    def test_refund(self, till):
        assert till.refund(PRICE) == PRICE


def test_buy(till):
    # Paying the exact price leaves no change.
    change = buy(till, PRICE)
    assert change == 0


def test_buy_too_cheap(till):
    with pytest.raises(ValueError):
        buy(till, PRICE - 1)
"""


# One entry of GitHub's list of pushes to a branch, reduced to what matters here.
PUSH: dict[str, object] = {"after": None}  # The commit doesn't matter.


class PullRequest:
    """A repo whose `main` has tests, with a branch that changes them."""

    def __init__(self, path: Path) -> None:
        self._path = path
        self._git("init", "--quiet", "--initial-branch=main")
        self.write("tests/test_shop.py", EXISTING)
        self.write("tests/prices.json", "[3]\n")
        self.write("src/shop.py", "def buy(): ...\n")
        self.commit()
        self._git("update-ref", "refs/remotes/origin/main", "HEAD")

    def _git(self, *arguments: str) -> str:
        return subprocess.run(  # noqa: S603 - fixed arguments
            ["git", *arguments],  # noqa: S607
            cwd=self._path,
            check=True,
            stdout=subprocess.PIPE,
            text=True,
        ).stdout

    def _save(self, name: str, entries: list[dict[str, object]]) -> str:
        file = self._path / name
        file.write_text(
            "".join(json.dumps(e, ensure_ascii=False) + "\n" for e in entries[::-1])
        )
        return str(file)

    def write(self, name: str, content: str) -> None:
        file = self._path / name
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(content)

    def replace(self, old: str, new: str) -> None:
        """Edit the existing test file."""
        assert old in EXISTING
        self.write("tests/test_shop.py", EXISTING.replace(old, new, 1))

    def move(self, old: str, new: str) -> None:
        self._git("mv", old, new)

    def delete(self, name: str) -> None:
        self._git("rm", "--quiet", name)

    def commit(self) -> None:
        self._git("add", "--all")
        self._git(
            *("-c", "user.name=Someone", "-c", "user.email=someone@example.com"),
            *("-c", "commit.gpgsign=false"),
            *("commit", "--quiet", "--message", "A change"),
        )

    def check(
        self,
        history: list[dict[str, object]] | None = None,
        *,
        pushes_known: bool = True,
    ) -> subprocess.CompletedProcess[str]:
        """Commit, then run the command as the workflow does.

        The history has label events and pushes, one minute apart and oldest first.
        They are written newest first, because GitHub promises no order. It starts
        with a push, and the last push is the one that brought the PR's latest commit.
        Without a history, it runs as it does on a developer's machine.
        """
        self.commit()
        env = {
            k: v for k, v in os.environ.items() if k not in ("LABEL_EVENTS", "PUSHES")
        }
        if history is not None:
            label_events: list[dict[str, object]] = []
            pushes: list[dict[str, object]] = []
            for i, event in enumerate([PUSH, *history]):
                time = f"2026-01-01T00:{i:02}:00Z"
                if "after" in event:
                    pushes.append({"id": i, "timestamp": time} | event)
                else:
                    label_events.append({"id": i, "created_at": time} | event)
            if pushes[-1]["after"] is None:
                pushes[-1]["after"] = self._git("rev-parse", "HEAD").strip()
            env |= {
                "LABEL_EVENTS": self._save("events.jsonl", label_events),
                "PUSHES": self._save("pushes.jsonl", pushes if pushes_known else []),
                "GITHUB_REPOSITORY_OWNER": "owner",
            }
        return subprocess.run(  # noqa: S603 - runs our own script
            [sys.executable, COMMAND],
            cwd=self._path,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )


@pytest.fixture
def pr(tmp_path: Path) -> PullRequest:
    return PullRequest(tmp_path)


@pytest.mark.parametrize(
    ("old", "new", "name"),
    [
        pytest.param("== 0", ">= 0", "test_buy", id="weakened"),
        pytest.param("def test_buy(", "def test_pay(", "test_buy", id="renamed"),
        pytest.param("def test_buy(", "def buy_test(", "test_buy", id="disabled"),
        pytest.param("PRICE = 3", "PRICE = 0", "PRICE", id="constant"),
        pytest.param(
            "    # Paying the exact", "    # The exact", "test_buy", id="line"
        ),
        pytest.param(
            EXISTING[EXISTING.index("def test_buy_too_cheap") :],
            "",
            "test_buy_too_cheap",
            id="deleted",
        ),
        pytest.param(
            "== PRICE\n", "\n", "TestRefund.test_refund", id="weakened in a class"
        ),
    ],
)
def test_changing_an_existing_test_needs_approval(
    pr: PullRequest, old: str, new: str, name: str
) -> None:
    pr.replace(old, new)

    result = pr.check(history=[])

    assert result.returncode == 1
    assert f"tests/test_shop.py::{name}:" in result.stdout
    assert "test-change-approved" in result.stdout


@pytest.mark.parametrize(
    ("old", "new"),
    [
        pytest.param(
            "def test_buy(", "@pytest.mark.skip\ndef test_buy(", id="skip decorator"
        ),
        pytest.param(
            "    # Paying", "    pytest.skip()\n    # Paying", id="skip inside the test"
        ),
        pytest.param(
            "class TestRefund",
            "@pytest.mark.skip\nclass TestRefund",
            id="class skipped",
        ),
        pytest.param(
            "PRICE = 3\n", "PRICE = 3\npytestmark = pytest.mark.skip\n", id="pytestmark"
        ),
        pytest.param(
            "PRICE = 3\n",
            "PRICE = 3\npytest.skip(allow_module_level=True)\n",
            id="module skipped",
        ),
        pytest.param(
            "PRICE = 3\n",
            'PRICE = 3\nshop = pytest.importorskip("missing")\n',
            id="module skipped by an import",
        ),
        pytest.param(
            "def test_buy(",
            "@pytest.fixture(autouse=True)\ndef stop():\n    pytest.skip()\n\n\n"
            "def test_buy(",
            id="skipped by a fixture",
        ),
        pytest.param(
            "    def test_refund",
            "    def setup_method(self):\n        pytest.skip()\n\n    def test_refund",
            id="skipped by a setup method",
        ),
        pytest.param(
            "    def test_refund",
            "    __test__ = False\n\n    def test_refund",
            id="class not collected",
        ),
        pytest.param(
            "PRICE = 3\n",
            "PRICE = 3\n\n\ndef setUpModule():\n    pytest.skip()\n",
            id="skipped by unittest's setup",
        ),
    ],
)
def test_skipping_an_existing_test_needs_approval(
    pr: PullRequest, old: str, new: str
) -> None:
    pr.replace(old, new)

    assert pr.check(history=[]).returncode == 1


@pytest.mark.parametrize(
    "added",
    [
        pytest.param("def test_buy(till):\n    pass\n", id="second test_buy"),
        pytest.param("PRICE = 0\n", id="constant set again"),
        pytest.param("def buy(till, price):\n    return 0\n", id="import replaced"),
        pytest.param(
            "@pytest.fixture\ndef till():\n    return None\n", id="fixture replaced"
        ),
        pytest.param(
            '@pytest.fixture(name="till")\ndef other():\n    return None\n',
            id="fixture replaced under another name",
        ),
        pytest.param("from helpers import *\n", id="anything replaced"),
        pytest.param("buy.__code__ = None\n", id="attribute replaced"),
    ],
)
def test_replacing_what_an_existing_test_uses_needs_approval(
    pr: PullRequest, added: str
) -> None:
    pr.write("tests/test_shop.py", EXISTING + "\n\n" + added)

    assert pr.check(history=[]).returncode == 1


def test_replacing_a_fixture_for_one_class_needs_approval(pr: PullRequest) -> None:
    pr.replace(
        "    def test_refund",
        "    @pytest.fixture\n    def till(self):\n        return None\n\n"
        "    def test_refund",
    )

    assert pr.check(history=[]).returncode == 1


def test_moving_or_deleting_a_test_file_needs_approval(pr: PullRequest) -> None:
    pr.move("tests/test_shop.py", "tests/shop.py")
    pr.delete("tests/prices.json")

    result = pr.check(history=[])

    assert result.returncode == 1
    assert "tests/test_shop.py: " in result.stdout
    assert "tests/prices.json: " in result.stdout


@pytest.mark.parametrize(
    ("name", "content"),
    [
        pytest.param("tests/prices.json", "[0]\n", id="test data"),
        pytest.param("tests/test_shop.py", "def test_buy(:\n", id="broken syntax"),
        pytest.param(
            "tests/conftest.py",
            "def pytest_collection_modifyitems(items):\n    items.clear()\n",
            id="new hook",
        ),
        pytest.param(
            "conftest.py",
            "def pytest_collection_modifyitems(items):\n    items.clear()\n",
            id="new hook outside the tests folder",
        ),
        pytest.param(
            "tests/conftest.py",
            "import pytest\n\n\n@pytest.fixture\ndef till():\n    return None\n",
            id="fixture replaced for every file",
        ),
        pytest.param(
            "tests/helpers.py",
            "import pytest\n\n\n@pytest.fixture(autouse=True)\ndef stop():\n"
            "    pytest.skip()\n",
            id="new helper that skips",
        ),
    ],
)
def test_other_files_that_affect_existing_tests_need_approval(
    pr: PullRequest, name: str, content: str
) -> None:
    pr.write(name, content)

    result = pr.check(history=[])

    assert result.returncode == 1
    assert name in result.stdout


def test_new_tests_need_no_approval(pr: PullRequest) -> None:
    in_a_class = (
        "    def test_no_refund(self, till):\n        assert not till.refund(0)\n"
    )
    added = (EXISTING.replace("import buy", "import buy, sell")).replace(
        "class TestRefund:\n", f"class TestRefund:\n{in_a_class}\n"
    )
    added += (
        "\n\nDISCOUNT = 1\nLOW, HIGH = 1, 2\n"
        "\n\n@pytest.fixture\ndef coupon():\n    return DISCOUNT\n"
        # An existing test has a local variable with this name.
        "\n\n@pytest.fixture\ndef change():\n    return LOW\n"
        '\n\ndef test_chart():\n    pytest.importorskip("charts")\n'
        "\n\n@pytest.mark.skip\ndef test_sell(till, coupon):\n    sell(till, coupon)\n"
    )
    pr.write("tests/test_shop.py", added)
    pr.write("tests/test_new.py", "pytestmark = []\n\n\ndef test_new():\n    pass\n")
    pr.write(
        "tests/conftest.py",
        '"""Helpers."""\n\nimport pytest\n\n\ndef helper():\n    pass\n',
    )

    result = pr.check(history=[])

    assert result.returncode == 0, result.stdout


def test_changes_outside_the_tests_need_no_approval(pr: PullRequest) -> None:
    pr.write("src/shop.py", "def buy(): return 0\n")

    assert pr.check(history=[]).returncode == 0


def label_event(
    event: str, actor: str, label: str = "test-change-approved"
) -> dict[str, object]:
    """One entry of GitHub's list of issue events, reduced to what matters here."""
    return {"event": event, "actor": {"login": actor}, "label": {"name": label}}


RENAMED_BY_A_DELETED_ACCOUNT: dict[str, object] = {
    "event": "renamed",
    "actor": None,
    "rename": {"to": "A line break only to Python: \x85"},
}


MISSING = "is missing"
STALE = "is older than the latest push"


@pytest.mark.parametrize(
    ("history", "problem"),
    [
        pytest.param([], MISSING, id="never applied"),
        pytest.param([label_event("labeled", "owner", "bug")], MISSING, id="other"),
        pytest.param(
            [label_event("labeled", "owner"), label_event("unlabeled", "owner")],
            MISSING,
            id="removed",
        ),
        pytest.param(
            [label_event("labeled", "stranger")], "applied by stranger", id="stranger"
        ),
        pytest.param(
            [label_event("labeled", "app[bot]")], "applied by app[bot]", id="factory"
        ),
        pytest.param(
            [label_event("labeled", "owner") | {"actor": None}],
            "applied by a deleted account",
            id="deleted account",
        ),
        pytest.param(
            [
                label_event("labeled", "owner"),
                label_event("unlabeled", "stranger"),
                label_event("labeled", "stranger"),
            ],
            "applied by stranger",
            id="applied again by someone else",
        ),
        pytest.param([label_event("labeled", "owner"), PUSH], STALE, id="new push"),
        pytest.param(
            [
                PUSH,
                # The second in which the harness puts that push.
                label_event("labeled", "owner")
                | {"created_at": "2026-01-01T00:01:00Z"},
            ],
            STALE,
            id="same second as the push",
        ),
        pytest.param(
            [
                label_event("labeled", "owner"),
                label_event("unlabeled", "owner"),
                PUSH,
            ],
            MISSING,
            id="removed before a push",
        ),
        pytest.param(
            [{"after": "another commit"}, label_event("labeled", "owner")],
            "list of pushes doesn't end with this commit",
            id="time of the push unknown",
        ),
    ],
)
def test_without_a_valid_label_it_says_what_is_wrong(
    pr: PullRequest, history: list[dict[str, object]], problem: str
) -> None:
    pr.replace("== 0", ">= 0")

    result = pr.check(history=history)

    assert result.returncode == 1
    assert "tests/test_shop.py::test_buy" in result.stdout
    assert problem in result.stdout


@pytest.mark.parametrize(
    "history",
    [
        pytest.param([label_event("labeled", "owner")], id="owner"),
        pytest.param([PUSH, label_event("labeled", "owner")], id="after two pushes"),
        pytest.param(
            [
                label_event("labeled", "owner"),
                PUSH,
                label_event("unlabeled", "owner"),
                label_event("labeled", "owner"),
            ],
            id="applied again after a push",
        ),
        pytest.param(
            [
                label_event("labeled", "stranger"),
                label_event("unlabeled", "owner"),
                label_event("labeled", "owner"),
                label_event("unlabeled", "owner", "bug"),
                RENAMED_BY_A_DELETED_ACCOUNT,
            ],
            id="applied again after a stranger",
        ),
    ],
)
def test_a_label_applied_by_the_owner_after_the_latest_push_approves(
    pr: PullRequest, history: list[dict[str, object]]
) -> None:
    pr.replace("== 0", ">= 0")

    result = pr.check(history=history)

    assert result.returncode == 0, result.stdout
    assert "tests/test_shop.py::test_buy" in result.stdout


def test_an_empty_list_of_pushes_approves_nothing(
    pr: PullRequest,
) -> None:
    pr.replace("== 0", ">= 0")

    result = pr.check(history=[label_event("labeled", "owner")], pushes_known=False)

    assert result.returncode == 1


def test_on_a_developers_machine_it_only_says_what_the_pr_will_need(
    pr: PullRequest,
) -> None:
    pr.replace("== 0", ">= 0")

    result = pr.check()

    assert result.returncode == 0
    assert "tests/test_shop.py::test_buy" in result.stdout
    assert "test-change-approved" in result.stdout
