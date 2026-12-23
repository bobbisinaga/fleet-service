.PHONY: check lint types test emails

# Every check a change must pass. They are independent: `make -j2 check` is faster.
check: lint types test emails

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
