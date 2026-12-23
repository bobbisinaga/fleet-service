import subprocess
import sys
from pathlib import Path

import pytest

COMMAND = Path(__file__).parents[1] / "gates" / "commit_emails.py"
PRIVATE = "1+someone@users.noreply.github.com"
REVEALING = "someone@example.com"


class Repo:
    """A clone whose `origin/main` holds one old commit with a revealing address."""

    def __init__(self, path: Path) -> None:
        self._path = path
        self.git("init", "--quiet")
        self.commit(author=REVEALING, committer=REVEALING)
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")

    def git(self, *args: str) -> str:
        return subprocess.run(  # noqa: S603 - fixed arguments from these tests
            ["git", *args],  # noqa: S607 - whichever git the developer uses
            cwd=self._path,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()

    def commit(self, author: str, committer: str) -> str:
        """Add a commit and return its short ID."""
        self.git(
            *("-c", f"author.email={author}", "-c", "author.name=Someone"),
            *("-c", f"committer.email={committer}", "-c", "committer.name=Someone"),
            *("-c", "commit.gpgsign=false"),
            *("commit", "--quiet", "--allow-empty", "--message", "A change"),
        )
        return self.git("rev-parse", "--short", "HEAD")

    def check(self) -> subprocess.CompletedProcess[str]:
        return subprocess.run(  # noqa: S603 - runs our own script
            [sys.executable, COMMAND],
            cwd=self._path,
            capture_output=True,
            text=True,
            check=False,
        )


@pytest.fixture
def repo(tmp_path: Path) -> Repo:
    return Repo(tmp_path)


def test_passes_when_every_new_commit_uses_a_github_noreply_address(repo: Repo) -> None:
    repo.commit(author=PRIVATE, committer=PRIVATE)
    # GitHub commits as this address when someone uses its website.
    repo.commit(author=PRIVATE, committer="noreply@github.com")

    assert repo.check().returncode == 0


@pytest.mark.parametrize(
    ("author", "committer"), [(REVEALING, PRIVATE), (PRIVATE, REVEALING)]
)
def test_fails_naming_the_commit_but_not_the_address(
    repo: Repo, author: str, committer: str
) -> None:
    bad = repo.commit(author, committer)
    good = repo.commit(author=PRIVATE, committer=PRIVATE)

    result = repo.check()

    assert result.returncode == 1
    assert bad in result.stdout
    assert good not in result.stdout
    # The log is public too.
    assert REVEALING not in result.stdout + result.stderr


def test_fails_when_it_cannot_tell_which_commits_are_new(repo: Repo) -> None:
    repo.git("update-ref", "-d", "refs/remotes/origin/main")

    assert repo.check().returncode != 0
