"""Process exit codes, and the one rule for combining them.

A run can end for several reasons at once (a breached threshold *and* a
collector that refused the metrics), but a process has one exit code. The
precedence lives here so the HTTP, WebSocket, library and ``summary`` paths
cannot drift apart.

====  =============================================================
Code  Meaning
====  =============================================================
0     Clean run
1     The run failed after it started (all requests failed, worker
      crash, an output that became unwritable, ...)
2     A ``--threshold`` was breached, or ``--autofind`` found no
      sustainable load
3     A ``--fail-on`` rule fired or could not be evaluated
4     Only the OTel/Prometheus export failed; the benchmark itself was
      clean
64    Invalid command line (sysexits ``EX_USAGE``): a bad flag or value,
      or a file or path the command line names is missing or invalid.
      Reported before any request is sent, and never combined with
      another code
130   Interrupted (SIGINT or SIGTERM), in every mode. A distributed
      worker returns it when its run was cut short by its own signal
      or by the master's ``stop``; a master returns it when it was
      signalled or when any worker's result says that worker was
      interrupted
====  =============================================================
"""

from __future__ import annotations

from typing import Iterable, Protocol

__all__ = [
    "EXIT_EXPORT_FAILED",
    "EXIT_FAILED",
    "EXIT_INTERRUPTED",
    "EXIT_OK",
    "EXIT_REGRESSION",
    "EXIT_THRESHOLD",
    "EXIT_USAGE",
    "autofind_exit_code",
    "combine_exit_codes",
]

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_THRESHOLD = 2
EXIT_REGRESSION = 3
EXIT_EXPORT_FAILED = 4
#: A run stopped by SIGINT or SIGTERM. Both signals give 130 (the shell's value
#: for SIGINT), not 143 for SIGTERM: a caller that kills a run on a timeout
#: needs one code for "this was cut short", and the report marks it the same way.
#: Deliberately not in ``_PRECEDENCE``: an unknown code ranks above every verdict,
#: so an interrupt is never masked by a threshold or a failed export.
EXIT_INTERRUPTED = 130
#: sysexits ``EX_USAGE``: the command line (or a file it names) is invalid. Raised
#: before any request is sent, so it is never combined with a run verdict.
EXIT_USAGE = 64

#: EXIT_USAGE leads for clarity only: a usage error ends the process before any
#: run verdict exists, so it never meets another code in practice.
#:
#: Strongest first: an absolute threshold breach beats a relative regression,
#: which beats a failed run, which beats a failed telemetry export. A failed
#: export is a statement about the collector, so it never hides a verdict about
#: the target.
_PRECEDENCE = (
    EXIT_USAGE,
    EXIT_THRESHOLD,
    EXIT_REGRESSION,
    EXIT_FAILED,
    EXIT_EXPORT_FAILED,
    EXIT_OK,
)
_RANK = {code: len(_PRECEDENCE) - i for i, code in enumerate(_PRECEDENCE)}


def combine_exit_codes(*codes: int) -> int:
    """Return the exit code that wins among *codes*.

    Precedence is 2 > 3 > 1 > 4 > 0. A code this module does not know (130 for
    an interrupt, a signal-derived code) ranks above all of them, so it is never
    masked; among several unknown codes the numerically largest wins. With no
    arguments the result is 0.
    """
    best = EXIT_OK
    best_key = (_RANK[EXIT_OK], EXIT_OK)
    for code in codes:
        key = (_RANK.get(code, len(_PRECEDENCE) + 1), code)
        if key > best_key:
            best, best_key = code, key
    return best


class _StepLike(Protocol):
    """The fields of a ``StepResult`` that the autofind exit code reads."""

    total_requests: int
    total_errors: int
    passed: bool
    export_errors: list[dict[str, str]]
    interrupted: bool
    cut_off: int


def autofind_exit_code(steps: Iterable[_StepLike]) -> int:
    """Return the exit code of an ``--autofind`` run from its step results.

    * 1 when every request in every step failed (connection errors or HTTP 4xx/5xx).
      A request that was cut off got no answer either. A step with no requests is
      not counted as all-failed.
    * 0 when some step passed the ``--max-p95``/``--max-error-rate`` gate.
    * 2 when the target responded but no step passed (no sustainable load).
    * 4 combined in (via :func:`combine_exit_codes`) when any step's metrics
      export failed, so it only decides the code when nothing stronger fired.
    * 130 when a signal interrupted the ramp. That step's numbers are partial, so
      it is left out of the verdict above, and 130 outranks every other code.

    No steps at all means no sustainable load: 2.
    """
    all_items = list(steps)
    interrupted = EXIT_INTERRUPTED if any(s.interrupted for s in all_items) else EXIT_OK
    items = [s for s in all_items if not s.interrupted]
    all_failed = bool(items) and all(
        s.total_errors + s.cut_off > 0 and s.total_errors >= s.total_requests for s in items
    )
    if all_failed:
        base = EXIT_FAILED
    elif any(s.passed for s in items):
        base = EXIT_OK
    else:
        base = EXIT_THRESHOLD
    export = EXIT_EXPORT_FAILED if any(s.export_errors for s in items) else EXIT_OK
    return combine_exit_codes(base, export, interrupted)
