"""Process exit codes, and the one rule for combining them.

A run can end for several reasons at once (a breached threshold *and* a
collector that refused the metrics), but a process has one exit code. The
precedence lives here so the HTTP, WebSocket, library and ``summary`` paths
cannot drift apart.

====  =============================================================
Code  Meaning
====  =============================================================
0     Clean run
1     The run failed (all requests failed, worker crash, unwritable
      output, ...); ``compare``/``summary`` usage errors
2     A ``--threshold`` was breached (argparse usage errors also use 2)
3     A ``--fail-on`` baseline regression fired
4     Only the OTel/Prometheus export failed; the benchmark itself was
      clean
130   Interrupted (SIGINT)
====  =============================================================
"""

from __future__ import annotations

__all__ = [
    "EXIT_EXPORT_FAILED",
    "EXIT_FAILED",
    "EXIT_OK",
    "EXIT_REGRESSION",
    "EXIT_THRESHOLD",
    "combine_exit_codes",
]

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_THRESHOLD = 2
EXIT_REGRESSION = 3
EXIT_EXPORT_FAILED = 4

#: Strongest first: an absolute threshold breach beats a relative regression,
#: which beats a failed run, which beats a failed telemetry export. A failed
#: export is a statement about the collector, so it never hides a verdict about
#: the target.
_PRECEDENCE = (EXIT_THRESHOLD, EXIT_REGRESSION, EXIT_FAILED, EXIT_EXPORT_FAILED, EXIT_OK)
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
