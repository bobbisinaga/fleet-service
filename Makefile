.PHONY: check lint types test

# Every check a change must pass. They are independent: `make -j2 check` is faster.
check: lint types test

lint:
	uv run --locked ruff check .
	uv run --locked ruff format --check .

types:
	uv run --locked pyright

test:
	uv run --locked pytest --cov
