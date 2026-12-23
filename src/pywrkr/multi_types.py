"""Plain data types shared by the multi-URL runner and its baseline gate.

Kept free of imports from the rest of pywrkr's multi-URL code, so that
``multi_url`` and ``multi_baseline`` can both use them without an import cycle.
``multi_url`` re-exports every name here.
"""

from dataclasses import dataclass, field

from pywrkr.config import BenchmarkConfig, WorkerStats

#: The methods a URL file can name. The reader refuses any other word before a
#: URL, so the importers must not write one.
HTTP_METHODS = ("GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS")


@dataclass
class UrlEntry:
    """A single entry from a URL file."""

    url: str
    method: str = "GET"


@dataclass
class MultiUrlResult:
    """Result for a single URL in multi-URL mode."""

    url: str
    method: str
    stats: WorkerStats
    duration: float
    exit_code: int
    started_at: str | None = None
    #: Failed observability exports for this endpoint (redacted).
    export_errors: list[dict[str, str]] = field(default_factory=list)
    #: A signal cut this endpoint short, so its numbers are partial.
    interrupted: bool = False
    #: The config this endpoint ran with; ``None`` for hand-built results.
    config: BenchmarkConfig | None = None
    #: The ``(Threshold, actual, passed)`` triples the endpoint's gate saw;
    #: ``None`` when no thresholds were configured (or for hand-built results).
    thresholds: list[tuple] | None = None
    #: The duration the benchmark itself measured (what its threshold verdicts
    #: and a single run use), without reporting and exports. ``None`` for
    #: hand-built results; ``duration`` is then used for rates.
    measured_duration: float | None = None
