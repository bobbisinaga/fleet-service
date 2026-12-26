"""Who applied a label to a PR, and when. The PR's own list of labels says neither."""

import os
from typing import Any


def applied_by_owner(events: list[dict[str, Any]], name: str) -> dict[str, Any] | None:
    """The event that put the label on the PR, if it's still there and the owner did it.

    `events` are GitHub's issue events for the PR.
    """
    about_label = [
        event
        for event in events
        if event["event"] in ("labeled", "unlabeled") and event["label"]["name"] == name
    ]
    if not about_label:
        return None
    # GitHub doesn't document the order of the list. IDs only go up.
    last = max(about_label, key=lambda event: event["id"])
    if last["event"] != "labeled" or last["actor"] is None:  # None: account deleted.
        return None
    by_owner = last["actor"]["login"] == os.environ["GITHUB_REPOSITORY_OWNER"]
    return last if by_owner else None
