"""The single verdict on a PR: green only when every expected check passed.

Reads the workflow's `needs` context as JSON on stdin and exits 1 when red.
Uses only the standard library, so the verdict doesn't depend on an install step.
"""

import json
import sys

# Listed here as well as in the workflow, so that a check dropped from the
# workflow is reported as missing instead of silently no longer counting.
EXPECTED_CHECKS = ("lint", "types", "test", "emails", "changed-tests")


def main() -> int:
    needs: dict[str, dict[str, object]] = json.load(sys.stdin)
    results: dict[str, object] = dict.fromkeys(EXPECTED_CHECKS, "missing")
    results |= {check: need["result"] for check, need in needs.items()}
    for check, result in results.items():
        print(f"{check}: {result}")

    not_passed = [check for check, result in results.items() if result != "success"]
    if not_passed:
        # "::error::" makes GitHub show the line on the PR's checks page.
        print(
            f"::error::PR Readiness: red. Did not pass: {', '.join(not_passed)}. "
            "A failed check's own log says why."
        )
        return 1
    print("PR Readiness: green")
    return 0


if __name__ == "__main__":
    sys.exit(main())
