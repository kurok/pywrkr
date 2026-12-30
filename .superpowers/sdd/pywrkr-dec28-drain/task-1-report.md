# Task 1 report: Separate response drain from runner stalls

## Change

Updated only `tests/test_rate_shortfall.py::TestSendSpan.test_a_drain_after_the_last_send_is_not_a_shortfall` to use 3 requests, 3 connections, 5 rps, and `?ms=500`. The scheduled send window remains 0.6 seconds, the helper's 90% floor remains in force, and the assertions still check request count, success verdict, and rate span. Reworded the comment to describe the response drain after the send window.

## Tests and checks

- Baseline focused test: passed with localhost access (1 passed).
- `UV_NO_CACHE=1 uv run --no-sync pytest -n 0 tests/test_rate_shortfall.py`: passed (80 passed).
- `UV_NO_CACHE=1 uv run --no-sync ruff format --check tests/test_rate_shortfall.py`: passed.
- `UV_NO_CACHE=1 uv run --no-sync ruff check tests/test_rate_shortfall.py`: passed.
- `git diff --check`: passed.

The first sandboxed baseline attempt could not bind `127.0.0.1` (`PermissionError`); rerunning with the requested localhost access succeeded.

## Self-review

Only the assigned test and this report are changed. No production code or unrelated tests were modified. The test's existing 90% floor remains configured by `_run`'s default, and the span assertion is unchanged.

## Concerns

None.
