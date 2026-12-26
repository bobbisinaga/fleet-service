import json
import subprocess
import sys
from pathlib import Path

import pytest

COMMAND = Path(__file__).parents[1] / "gates" / "pr_readiness.py"


def pr_readiness(results: dict[str, str]) -> subprocess.CompletedProcess[str]:
    """Run the command as the workflow does, with GitHub's `needs` JSON on stdin."""
    needs = {name: {"result": result} for name, result in results.items()}
    return subprocess.run(  # noqa: S603 - runs our own script
        [sys.executable, COMMAND],
        input=json.dumps(needs),
        capture_output=True,
        text=True,
        check=False,
    )


ALL_PASSED = dict.fromkeys(
    ["lint", "types", "test", "emails", "changed-tests"], "success"
)


def test_green_when_every_expected_check_passed() -> None:
    verdict = pr_readiness(ALL_PASSED)

    assert verdict.returncode == 0
    assert "PR Readiness: green" in verdict.stdout


@pytest.mark.parametrize("result", ["failure", "skipped", "cancelled"])
def test_red_when_an_expected_check_did_not_pass(result: str) -> None:
    verdict = pr_readiness(ALL_PASSED | {"types": result})

    assert verdict.returncode == 1
    assert "PR Readiness: red" in verdict.stdout
    assert f"types: {result}" in verdict.stdout


def test_red_when_an_expected_check_is_missing() -> None:
    verdict = pr_readiness(
        {check: result for check, result in ALL_PASSED.items() if check != "test"}
    )

    assert verdict.returncode == 1
    assert "PR Readiness: red" in verdict.stdout
    assert "test: missing" in verdict.stdout


def test_red_when_a_check_nobody_listed_as_expected_fails() -> None:
    verdict = pr_readiness(ALL_PASSED | {"new": "failure"})

    assert verdict.returncode == 1
    assert "new: failure" in verdict.stdout


def test_repeats_the_reason_that_a_failed_check_gave() -> None:
    needs: dict[str, object] = {name: {"result": "success"} for name in ALL_PASSED}
    needs["review-result"] = {
        "result": "failure",
        "outputs": {"reason": "the Review failed"},
    }
    verdict = subprocess.run(  # noqa: S603 - runs our own script
        [sys.executable, COMMAND],
        input=json.dumps(needs),
        capture_output=True,
        text=True,
        check=False,
    )

    assert verdict.returncode == 1
    assert "review-result (the Review failed)" in verdict.stdout
