"""Whether the factory's Review allows a merge: it passed, or the owner overruled it.

The Review runs in a workflow of its own and leaves a commit status. This waits for the
one on the given commit, and exits 1 when it doesn't allow a merge or never comes.
Uses only the standard library and `gh`, so it doesn't depend on an install step.
"""

import argparse
import json
import os
import subprocess
import sys
import time
from datetime import datetime
from typing import Any

from labels import applied_by_owner

LABEL = "review-overruled"
CONTEXT = "Review"  # the name of the Review's commit status
RUN_AGAIN = "Run the Review again, and when it is done, this PR's failed jobs."
OVERRULE = f"Or the repo's owner overrules it with the label {LABEL}."
# By the first words of the status, which the factory's `review` command writes.
REASONS = {
    "blocked": f"the Review found a problem, see its comment. {OVERRULE}",
    "failed": f"the Review failed, so it says nothing about the PR. {RUN_AGAIN} "
    f"{OVERRULE}",
    "not reviewed": f"the PR was not reviewed, see the comment. {OVERRULE}",
}
MISSING = f"the Review's result is missing, and no label replaces it. {RUN_AGAIN}"


def github(path: str) -> list[dict[str, Any]]:
    """Every item of a list on GitHub."""
    command = ["gh", "api", "--paginate", "--jq", ".[]", f"{path}?per_page=100"]
    output = subprocess.run(  # noqa: S603 - no shell, and our own arguments
        command, stdout=subprocess.PIPE, text=True, check=True
    ).stdout
    # Not splitlines(), which also splits at characters that JSON leaves unescaped.
    return [json.loads(line) for line in output.split("\n") if line]


def find_result(repo: str, commit: str) -> dict[str, Any] | None:
    """The commit's newest Review status, by the workflow or by the owner."""
    trusted = ("github-actions[bot]", os.environ["GITHUB_REPOSITORY_OWNER"])
    results = [
        status
        for status in github(f"repos/{repo}/commits/{commit}/statuses")
        if status["context"] == CONTEXT
        and status["creator"] is not None  # None: account deleted.
        and status["creator"]["login"] in trusted
    ]
    return max(results, key=lambda status: status["id"], default=None)


def wait_for_result(
    repo: str, commit: str, wait: float, pause: float
) -> dict[str, Any] | None:
    deadline = time.monotonic() + wait
    while True:
        try:
            if result := find_result(repo, commit):
                return result
        except subprocess.CalledProcessError:
            pass  # `gh` printed why. One failed request shouldn't end the wait.
        if time.monotonic() >= deadline:
            return None
        time.sleep(pause)


def overruled(repo: str, pr: int, result: dict[str, Any]) -> bool:
    """Whether the owner's label came after the result, so that it is about this one."""
    label = applied_by_owner(github(f"repos/{repo}/issues/{pr}/events"), LABEL)
    if label is None:
        return False
    applied, given = (
        datetime.fromisoformat(item["created_at"]) for item in (label, result)
    )
    if applied > given:
        return True
    print(f"{LABEL} is older than this result. Remove it and apply it again.")
    return False


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--commit", required=True, help="the PR's latest commit")
    parser.add_argument("--pr", type=int, required=True)
    # Longer than the 20 minutes after which GitHub stops a Review.
    parser.add_argument("--wait", type=float, default=25 * 60, help="in seconds")
    parser.add_argument("--pause", type=float, default=10, help="in seconds")
    args = parser.parse_args()
    repo = os.environ["GITHUB_REPOSITORY"]

    result = wait_for_result(repo, args.commit, args.wait, args.pause)
    if result is None:
        reason = MISSING
    elif result["state"] == "success":
        print("Review: passed")
        return 0
    elif overruled(repo, args.pr, result):
        print("Review: overruled by the repo's owner")
        return 0
    else:
        kind = result["description"].split(":")[0]
        reason = REASONS.get(kind, f"the Review did not pass. {OVERRULE}")
    # "::error::" makes GitHub show the line on the PR's checks page.
    print(f"::error::Not released: {reason}")
    # For PR Readiness, which repeats it.
    with open(os.environ["GITHUB_OUTPUT"], "a") as output:
        output.write(f"reason={reason}\n")
    return 1


if __name__ == "__main__":
    sys.exit(main())
