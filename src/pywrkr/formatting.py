"""How byte counts and durations are written for people. JSON output keeps the exact numbers."""

import math


def format_bytes(n: float) -> str:
    """Format byte count to human-readable string (B/KB/MB/GB/TB)."""
    for unit in ("B", "KB", "MB", "GB"):
        if abs(n) < 1024:
            return f"{n:.2f}{unit}"
        n /= 1024
    return f"{n:.2f}TB"


def _step_decimals(step: float) -> int:
    """Decimals (at most 9) that show a tenth of *step*, so values one step apart differ."""
    if not math.isfinite(step) or step <= 0:
        return 0
    return min(9, max(0, 1 - math.floor(math.log10(step))))


def format_duration(secs: float, step: float = 0.0) -> str:
    """Format seconds to human-readable duration string (us/ms/s).

    There are two decimals, or more where values *step* seconds apart need them.
    """
    if abs(secs) < 0.001:
        scale, unit = 1_000_000, "us"
    elif abs(secs) < 1:
        scale, unit = 1000, "ms"
    else:
        scale, unit = 1, "s"
    return f"{secs * scale:.{max(2, _step_decimals(step * scale))}f}{unit}"
