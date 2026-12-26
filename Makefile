.PHONY: check lint types test emails changed-tests

# Every check a change must pass. They are independent: `make -j2 check` is faster.
check: lint types test emails changed-tests

lint:
	uv run --locked ruff check .
	uv run --locked ruff format --check .

types:
	uv run --locked pyright

test:
	uv run --locked pytest --cov

# Looks only at commits that aren't on origin/main yet.
emails:
	uv run --locked python gates/commit_emails.py

# Compares commits, so it doesn't see uncommitted changes. LABEL_EVENTS and PUSHES are set only on a PR.
changed-tests:
	uv run --locked python gates/changed_tests.py
