"""Fails when a commit that isn't on `origin/main` yet has a revealing email address.

Commits in a public repo show their author's and committer's addresses for good, and a
work address names an employer. Only GitHub's own noreply addresses are allowed.
"""

import subprocess
import sys

ALLOWED = ("@users.noreply.github.com", "noreply@github.com")


def main() -> int:
    log = subprocess.run(
        ["git", "log", "--format=%h %ae %ce", "origin/main..HEAD"],  # noqa: S607
        stdout=subprocess.PIPE,
        text=True,
        check=True,
    ).stdout
    revealing: list[str] = []
    for line in log.splitlines():
        commit, *emails = line.split(" ")
        if not all(email.endswith(ALLOWED) for email in emails):
            revealing.append(commit)

    if revealing:
        # The addresses stay out of the message, because CI logs are public.
        print(
            f"::error::Not a GitHub noreply address: {', '.join(revealing)}. "
            "Set user.email to yours, then rewrite these commits."
        )
        return 1
    print("Commit emails: all are GitHub noreply addresses")
    return 0


if __name__ == "__main__":
    sys.exit(main())
