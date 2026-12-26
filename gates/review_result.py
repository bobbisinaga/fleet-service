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
MISSING = (
    f"the Review's result is missing, and no label replaces it. {RUN_AGAIN} "
    "If the PR is by someone else, the owner must first close and reopen it."
)
# Events after which GitHub starts a new Review, maybe of a commit that has a result.
COMES_BACK = ("reopened", "head_ref_force_pushed")


def github(path: str) -> list[dict[str, Any]]:
    """Every item of a list on GitHub."""
    command = ["gh", "api", "--paginate", "--jq", ".[]", f"{path}?per_page=100"]
    output = subprocess.run(  # noqa: S603 - no shell, and our own arguments
        command, stdout=subprocess.PIPE, text=True, check=True
    ).stdout
    # Not splitlines(), which also splits at characters that JSON leaves unescaped.
    return [json.loads(line) for line in output.split("\n") if line]


def time_of(item: dict[str, Any]) -> datetime:
    return datetime.fromisoformat(item["created_at"])


def find_result(
    repo: str, commit: str, opened: datetime, events: list[dict[str, Any]]
) -> dict[str, Any] | None:
    """The commit's newest Review status, by the workflow or by the owner.

    One from before the commit last came to this PR doesn't count: a new Review is on
    its way, and a label from in between was about another commit.
    """
    came = [time_of(event) for event in events if event["event"] in COMES_BACK]
    since = max([opened, *came])
    trusted = ("github-actions[bot]", os.environ["GITHUB_REPOSITORY_OWNER"])
    results = [
        status
        for status in github(f"repos/{repo}/commits/{commit}/statuses")
        if status["context"] == CONTEXT
        and status["creator"] is not None  # None: account deleted.
        and status["creator"]["login"] in trusted
        and time_of(status) > since
    ]
    return max(results, key=lambda status: status["id"], default=None)


def overruled(result: dict[str, Any], events: list[dict[str, Any]]) -> bool:
    """Whether the owner's label came after the result, so that it is about this one."""
    label = applied_by_owner(events, LABEL)
    if label is None:
        return False
    if time_of(label) > time_of(result):
        return True
    print(f"{LABEL} is older than this result. Remove it and apply it again.")
    return False


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--commit", required=True, help="the PR's latest commit")
    parser.add_argument("--pr", type=int, required=True)
    parser.add_argument("--opened", type=datetime.fromisoformat, required=True)
    # Longer than the 20 minutes after which GitHub stops a Review.
    parser.add_argument("--wait", type=float, default=25 * 60, help="in seconds")
    parser.add_argument("--pause", type=float, default=15, help="in seconds")
    args = parser.parse_args()
    repo = os.environ["GITHUB_REPOSITORY"]

    deadline = time.monotonic() + args.wait
    events: list[dict[str, Any]] = []
    result = None
    while True:
        try:
            events = github(f"repos/{repo}/issues/{args.pr}/events")
            result = find_result(repo, args.commit, args.opened, events)
        except subprocess.CalledProcessError:
            pass  # `gh` printed why. One failed request shouldn't end the wait.
        if result or time.monotonic() >= deadline:
            break
        time.sleep(args.pause)

    if result is None:
        reason = MISSING
    elif result["state"] == "success":
        print("Review: passed")
        return 0
    elif overruled(result, events):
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
