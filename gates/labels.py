"""Who applied a label to a PR, and when. The PR's own list of labels says neither."""

import os
from typing import Any


def last_change(events: list[dict[str, Any]], name: str) -> dict[str, Any] | None:
    """The event that last put the label on the PR or took it off.

    `events` are GitHub's issue events for the PR.
    """
    about_label = [
        event
        for event in events
        if event["event"] in ("labeled", "unlabeled") and event["label"]["name"] == name
    ]
    # GitHub doesn't document the order of the list. IDs only go up.
    return max(about_label, key=lambda event: event["id"], default=None)


def applied_by_owner(events: list[dict[str, Any]], name: str) -> dict[str, Any] | None:
    """The event that put the label on the PR, if it's still there and the owner did it.

    `events` are GitHub's issue events for the PR.
    """
    last = last_change(events, name)
    if last is None or last["event"] != "labeled":
        return None
    if last["actor"] is None:  # The account was deleted.
        return None
    by_owner = last["actor"]["login"] == os.environ["GITHUB_REPOSITORY_OWNER"]
    return last if by_owner else None
