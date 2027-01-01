"""Traffic shaping profiles and rate limiter for pywrkr."""

from __future__ import annotations

import asyncio
import bisect
import math
import time
from collections.abc import Iterable

from pywrkr.input_files import iter_csv, read_input_text

# ---------------------------------------------------------------------------
# Traffic profiles -- advanced traffic shaping
# ---------------------------------------------------------------------------


class TrafficProfile:
    """Base class for traffic shaping profiles.

    A profile maps (elapsed_seconds, total_duration, base_rate) -> target_rate.
    """

    name: str = "custom"
    #: The ``--traffic-profile`` string this profile was parsed from, when it
    #: came from one. Distributed mode ships it to the workers so they shape
    #: their load the same way the master was asked to.
    spec: "str | None" = None

    def rate_at(self, elapsed: float, duration: float, base_rate: float) -> float:
        """Return the target RPS at *elapsed* seconds into a test of *duration*."""
        raise NotImplementedError

    def describe(self) -> str:
        """Return a human-readable description of this profile."""
        return self.name

    def next_breakpoint(self, elapsed: float, duration: float) -> "float | None":
        """The next time after *elapsed* at which the rate jumps or changes slope.

        The rate limiter integrates the rate segment by segment and never steps
        over a breakpoint, so a phase shorter than its sampling step (a 30 ms
        spike, a zero phase) is neither lost nor extended. ``None`` means "none
        known": a smooth curve, or a custom profile that does not say. A custom
        profile with a zero phase should name the end of it: a long zero stretch
        is crossed with growing steps, which can skip a short phase after it.
        """
        return None

    #: True when the rate is a straight line between two breakpoints (and after
    #: the last one). The limiter then solves each segment at once instead of
    #: sampling it.
    piecewise_linear: bool = False

    #: True when the profile sets absolute requests per second instead of
    #: scaling the base ``--rate``. In a cluster the base rate is split between
    #: the workers but an absolute level is not, so every worker runs the full
    #: levels and the cluster total is the level times the number of workers.
    absolute: bool = False

    def average_rate(
        self, window: float, duration: float, base_rate: float, steps: int = 10_000
    ) -> float:
        """Mean rate over the first *window* seconds of a run of *duration*.

        Smooth profiles use the midpoint rule on *steps* slices. Profiles with
        jumps can instead integrate each segment or use a closed form.
        """
        if window <= 0:
            return self.rate_at(0.0, duration, base_rate)
        total = 0.0
        for i in range(steps):
            total += self.rate_at((i + 0.5) * window / steps, duration, base_rate)
        return total / steps

    def _average_segments(
        self, window: float, duration: float, base_rate: float, edges: Iterable[float]
    ) -> float:
        """Integrate linear segments at their midpoints, away from either jump."""
        if window <= 0:
            return self.rate_at(0.0, duration, base_rate)
        total = left = 0.0
        for right in edges:
            if right >= window:
                break
            if right > left:  # ignore duplicate timestamps and points before t=0
                total += (right - left) * self.rate_at((left + right) / 2, duration, base_rate)
                left = right
        total += (window - left) * self.rate_at((left + window) / 2, duration, base_rate)
        return total / window


_EDGE_EPS = 1e-9
#: How long before the end of a run a profile that names no breakpoints is asked last.
_PROBE_MARGIN = 1e-6


def _next_multiple(elapsed: float, period: float) -> float:
    """Smallest multiple of *period* that is after *elapsed* (past rounding noise)."""
    return (math.floor(elapsed / period + _EDGE_EPS) + 1) * period


def _on_off_time(window: float, period: float, on_dur: float) -> float:
    """Seconds in ``[0, window)`` whose phase within *period* is below *on_dur*."""
    on_dur = min(on_dur, period)
    whole = math.floor(window / period)
    return whole * on_dur + min(window - whole * period, on_dur)


def _check_finite(**parameters: float) -> None:
    for name, value in parameters.items():
        if not math.isfinite(value):
            raise ValueError(f"{name} must be finite, got {value}")


class SineProfile(TrafficProfile):
    """Sinusoidal oscillation between *min_factor* and 1.0 of base_rate.

    Parameters:
        cycles  -- number of full sine cycles over the test duration (default 2)
        min     -- minimum rate as a fraction of base_rate (default 0.1)
    """

    name = "sine"

    def __init__(self, cycles: float = 2.0, min_factor: float = 0.1):
        _check_finite(cycles=cycles)
        if not (0 <= min_factor <= 1):
            raise ValueError(f"SineProfile min_factor must be between 0 and 1, got {min_factor}")
        self.cycles = cycles
        self.min_factor = min_factor

    def rate_at(self, elapsed: float, duration: float, base_rate: float) -> float:
        if duration <= 0:
            return base_rate
        progress = elapsed / duration
        # oscillate between min_factor and 1.0
        amplitude = (1.0 - self.min_factor) / 2.0
        mid = self.min_factor + amplitude
        factor = mid + amplitude * math.sin(2 * math.pi * self.cycles * progress)
        return base_rate * factor

    def describe(self) -> str:
        return f"sine (cycles={self.cycles}, min={self.min_factor:.0%})"


class StepProfile(TrafficProfile):
    """Step function -- hold each level for an equal fraction of duration.

    Parameters:
        levels -- comma-separated RPS values (e.g. "100,500,1000,200")
    """

    name = "step"
    piecewise_linear = True
    absolute = True

    def __init__(self, levels: list[float]):
        if not levels:
            raise ValueError("step profile requires at least one level")
        for i, level in enumerate(levels):
            if not math.isfinite(level):
                raise ValueError(f"StepProfile level at index {i} must be finite, got {level}")
            if level < 0:
                raise ValueError(
                    f"StepProfile levels must be non-negative, got {level} at index {i}"
                )
        self.levels = levels

    def rate_at(self, elapsed: float, duration: float, base_rate: float) -> float:
        if duration <= 0:
            return self.levels[0]
        n = len(self.levels)
        idx = max(0, min(int(elapsed / duration * n), n - 1))
        return self.levels[idx]

    def next_breakpoint(self, elapsed: float, duration: float) -> "float | None":
        if duration <= 0 or len(self.levels) < 2:
            return None
        nxt = _next_multiple(elapsed, duration / len(self.levels))
        return nxt if nxt < duration - _EDGE_EPS else None

    def average_rate(
        self, window: float, duration: float, base_rate: float, steps: int = 10_000
    ) -> float:
        n = len(self.levels)
        edges = (duration * (i / n) for i in range(1, n))
        return self._average_segments(window, duration, base_rate, edges)

    def describe(self) -> str:
        return f"step (levels={','.join(f'{lv:.0f}' for lv in self.levels)})"


class SawtoothProfile(TrafficProfile):
    """Repeating linear ramp from *min_factor* to 1.0, then reset.

    Parameters:
        cycles -- number of sawtooth cycles (default 3)
        min    -- minimum rate fraction (default 0.1)
    """

    name = "sawtooth"
    piecewise_linear = True

    def __init__(self, cycles: float = 3.0, min_factor: float = 0.1):
        _check_finite(cycles=cycles)
        if not (0 <= min_factor <= 1):
            raise ValueError(
                f"SawtoothProfile min_factor must be between 0 and 1, got {min_factor}"
            )
        self.cycles = cycles
        self.min_factor = min_factor

    def rate_at(self, elapsed: float, duration: float, base_rate: float) -> float:
        if duration <= 0:
            return base_rate
        cycle_pos = (elapsed / duration * self.cycles) % 1.0
        factor = self.min_factor + (1.0 - self.min_factor) * cycle_pos
        return base_rate * factor

    def next_breakpoint(self, elapsed: float, duration: float) -> "float | None":
        if duration <= 0 or self.cycles == 0:
            return None
        return _next_multiple(elapsed, duration / abs(self.cycles))

    def describe(self) -> str:
        return f"sawtooth (cycles={self.cycles}, min={self.min_factor:.0%})"


class SquareProfile(TrafficProfile):
    """Alternates between base_rate and base_rate * *low_factor*.

    Parameters:
        cycles -- number of on/off cycles (default 3)
        low    -- low-phase rate fraction (default 0.2)
    """

    name = "square"
    piecewise_linear = True

    def __init__(self, cycles: float = 3.0, low_factor: float = 0.2):
        _check_finite(cycles=cycles)
        if not (0 <= low_factor <= 1):
            raise ValueError(f"SquareProfile low_factor must be between 0 and 1, got {low_factor}")
        self.cycles = cycles
        self.low_factor = low_factor

    def rate_at(self, elapsed: float, duration: float, base_rate: float) -> float:
        if duration <= 0:
            return base_rate
        cycle_pos = (elapsed / duration * self.cycles) % 1.0
        return base_rate if cycle_pos < 0.5 else base_rate * self.low_factor

    def next_breakpoint(self, elapsed: float, duration: float) -> "float | None":
        if duration <= 0 or self.cycles == 0:
            return None
        return _next_multiple(elapsed, duration / abs(self.cycles) / 2.0)

    def describe(self) -> str:
        return f"square (cycles={self.cycles}, low={self.low_factor:.0%})"

    def average_rate(
        self, window: float, duration: float, base_rate: float, steps: int = 10_000
    ) -> float:
        if duration <= 0 or window <= 0 or self.cycles <= 0:
            return super().average_rate(window, duration, base_rate, steps)
        high = _on_off_time(window, duration / self.cycles, duration / self.cycles / 2.0)
        return base_rate * (high + (window - high) * self.low_factor) / window


class SpikeProfile(TrafficProfile):
    """Baseline rate with periodic sharp spikes.

    Parameters:
        interval  -- seconds between spike starts (default 10)
        spike_dur -- duration of each spike in seconds (default 2)
        multiplier -- spike rate = base_rate * multiplier (default 5)
        baseline   -- baseline rate fraction between spikes (default 0.2)
    """

    name = "spike"
    piecewise_linear = True

    def __init__(
        self,
        interval: float = 10.0,
        spike_dur: float = 2.0,
        multiplier: float = 5.0,
        baseline: float = 0.2,
    ):
        _check_finite(
            interval=interval, spike_dur=spike_dur, multiplier=multiplier, baseline=baseline
        )
        if interval <= 0:
            raise ValueError(f"SpikeProfile interval must be greater than 0, got {interval}")
        if spike_dur <= 0:
            raise ValueError(f"SpikeProfile spike_dur must be greater than 0, got {spike_dur}")
        if multiplier < 0:
            raise ValueError(f"SpikeProfile multiplier must be non-negative, got {multiplier}")
        if baseline < 0:
            raise ValueError(f"SpikeProfile baseline must be non-negative, got {baseline}")
        self.interval = interval
        self.spike_dur = spike_dur
        self.multiplier = multiplier
        self.baseline = baseline

    def rate_at(self, elapsed: float, duration: float, base_rate: float) -> float:
        if self.interval <= 0:
            return base_rate * self.baseline
        phase = elapsed % self.interval
        if phase < self.spike_dur:
            return base_rate * self.multiplier
        return base_rate * self.baseline

    def next_breakpoint(self, elapsed: float, duration: float) -> "float | None":
        k = math.floor(elapsed / self.interval + _EDGE_EPS)
        end_of_spike = k * self.interval + self.spike_dur
        if end_of_spike > elapsed + _EDGE_EPS:
            return end_of_spike
        return (k + 1) * self.interval

    def average_rate(
        self, window: float, duration: float, base_rate: float, steps: int = 10_000
    ) -> float:
        if window <= 0:
            return self.rate_at(0.0, duration, base_rate)
        spiking = _on_off_time(window, self.interval, self.spike_dur)
        return base_rate * (spiking * self.multiplier + (window - spiking) * self.baseline) / window

    def describe(self) -> str:
        return (
            f"spike (interval={self.interval}s, dur={self.spike_dur}s, "
            f"x{self.multiplier}, baseline={self.baseline:.0%})"
        )


class BusinessHoursProfile(TrafficProfile):
    """Simulates a 24-hour business day traffic curve compressed into test duration.

    The curve peaks at "midday" (50% through) and has low traffic at
    "night" (start and end).
    """

    name = "business-hours"

    def rate_at(self, elapsed: float, duration: float, base_rate: float) -> float:
        if duration <= 0:
            return base_rate
        # Map elapsed to 0..24 "hours"
        hour = (elapsed / duration) * 24.0
        # Piecewise model: ramp up 6-9, peak 9-17, ramp down 17-21, low 21-6
        if hour < 6:
            factor = 0.05
        elif hour < 9:
            factor = 0.05 + 0.95 * ((hour - 6) / 3.0)
        elif hour < 17:
            # Slight midday dip
            mid_progress = (hour - 9) / 8.0
            factor = 1.0 - 0.15 * math.sin(math.pi * mid_progress)
        elif hour < 21:
            factor = 1.0 - 0.95 * ((hour - 17) / 4.0)
        else:
            factor = 0.05
        return base_rate * factor

    def next_breakpoint(self, elapsed: float, duration: float) -> "float | None":
        if duration <= 0:
            return None
        for hour in (6.0, 9.0, 17.0, 21.0):
            at = duration * hour / 24.0
            if at > elapsed + _EDGE_EPS:
                return at
        return None

    def describe(self) -> str:
        return "business-hours (24h curve compressed to test duration)"


def _is_number(text: str) -> bool:
    try:
        float(text)
    except ValueError:
        return False
    return True


class CsvProfile(TrafficProfile):
    """Replay a traffic curve from a CSV file.

    The CSV must have at least two columns. The first row is treated as a header
    if the first cell is non-numeric.

    Supported column layouts (auto-detected):
        time_sec, rate        -- absolute RPS at each time offset
        time_sec, multiplier  -- factor applied to base_rate (if header says
                                 "multiplier" or "factor")

    Between data points the rate is linearly interpolated.  Before the first
    point and after the last, the nearest value is held.  A repeated time is a
    step: the rate is interpolated toward the first row of that time until the
    time is reached, and from then on the last row of that time applies (any
    rows between them are ignored).  Times and values must be finite and
    values non-negative.
    """

    name = "csv"

    piecewise_linear = True

    def __init__(self, filepath: str):
        self.filepath = filepath
        self._times: list[float] = []
        self._values: list[float] = []
        self._is_multiplier: bool = False
        self._load(filepath)

    @classmethod
    def from_points(
        cls, filepath: str, points: "list[tuple[float, float]]", is_multiplier: bool
    ) -> "CsvProfile":
        """Build a profile from already-parsed points, reading no file.

        A distributed worker has the master's CSV path but not the file, so the
        points travel on the wire instead.
        """
        profile = cls.__new__(cls)
        profile.filepath = filepath
        profile._times = [float(t) for t, _ in points]
        profile._values = [float(v) for _, v in points]
        profile._is_multiplier = is_multiplier
        if not profile._times:
            raise ValueError("CSV traffic profile has no data points")
        for n, (t, v) in enumerate(zip(profile._times, profile._values), start=1):
            profile._check_point(filepath, n, t, v)
        profile._check_monotonic_times(filepath)
        return profile

    @property
    def points(self) -> "list[tuple[float, float]]":
        """The parsed (time, value) pairs, for serialization."""
        return list(zip(self._times, self._values))

    @property
    def absolute(self) -> bool:  # type: ignore[override]
        """True for a CSV of absolute rates, which no worker scales down."""
        return not self._is_multiplier

    @property
    def is_multiplier(self) -> bool:
        """True when the CSV's second column scales base_rate rather than setting it."""
        return self._is_multiplier

    def _check_point(self, source: str, line: int, t: float, v: float) -> None:
        """Refuse a time or value the profile cannot apply.

        A negative rate or multiplier is a data error that would otherwise act
        like "send nothing for that phase". NaN and infinity are worse: NaN
        switches the rate limiter off and infinity removes the limit. Used by
        _load (line = CSV line) and from_points (line = point number).
        """
        what = "multiplier" if self._is_multiplier else "rate"
        if not math.isfinite(t):
            raise ValueError(
                f"CSV traffic profile time must be finite ({source}, line {line}): {t:g}"
            )
        if not math.isfinite(v):
            raise ValueError(
                f"CSV traffic profile {what} must be finite ({source}, line {line}): {v:g}"
            )
        if v < 0:
            raise ValueError(
                f"CSV traffic profile {what} must not be negative ({source}, line {line}): {v:g}"
            )

    def _check_monotonic_times(self, source: str) -> None:
        if any(self._times[j] < self._times[j - 1] for j in range(1, len(self._times))):
            raise ValueError(f"CSV traffic profile times must be non-decreasing: {source}")

    def _load(self, filepath: str) -> None:
        """Load and parse CSV data points from file."""
        text = read_input_text(filepath, "CSV traffic profile", newline="")
        rows = [
            (line, row)
            for line, row in iter_csv(
                text, f"CSV traffic profile {filepath}", whitespace_as_blank=True
            )
            if row
        ]
        if not rows:
            raise ValueError(f"CSV traffic profile is empty: {filepath}")

        # Detect header
        start = 0
        first_line, first_row = rows[0]
        try:
            float(first_row[0])
        except (ValueError, IndexError):
            if len(first_row) < 2:
                raise ValueError(
                    f"CSV traffic profile row must have at least two columns "
                    f"({filepath}, line {first_line}): {first_row!r}"
                )
            if _is_number(first_row[1]):
                # A header has text in both cells. Dropping this row would lose a point.
                raise ValueError(
                    f"Invalid time in CSV traffic profile {filepath} "
                    f"(line {first_line}): {first_row!r}"
                ) from None
            header = [c.strip().lower() for c in first_row]
            self._is_multiplier = any(h in ("multiplier", "factor") for h in header)
            start = 1

        for i, row in rows[start:]:
            if len(row) < 2:
                raise ValueError(
                    f"CSV traffic profile row must have at least two columns "
                    f"({filepath}, line {i}): {row!r}"
                )
            try:
                t, v = float(row[0]), float(row[1])
            except ValueError as e:
                raise ValueError(
                    f"Invalid numeric value in CSV traffic profile {filepath} (line {i}): {row!r}"
                ) from e
            self._check_point(filepath, i, t, v)
            self._times.append(t)
            self._values.append(v)

        if not self._times:
            raise ValueError(f"No data points in CSV traffic profile: {filepath}")

        # rate_at relies on a binary search and positional clamps that assume the
        # time column is monotonically increasing.  Reject out-of-order input so
        # hand-edited/concatenated exports surface an error instead of silently
        # returning wrong rates.
        self._check_monotonic_times(filepath)

    def rate_at(self, elapsed: float, duration: float, base_rate: float) -> float:
        times, values = self._times, self._values
        # Clamp to range
        if elapsed < times[0]:
            raw = values[0]
        elif elapsed >= times[-1]:
            raw = values[-1]
        else:
            # Binary search for surrounding points
            lo, hi = 0, len(times) - 1
            while lo < hi - 1:
                mid = (lo + hi) // 2
                if times[mid] <= elapsed:
                    lo = mid
                else:
                    hi = mid
            # Linear interpolation
            t0, t1 = times[lo], times[hi]
            v0, v1 = values[lo], values[hi]
            frac = (elapsed - t0) / (t1 - t0) if t1 != t0 else 0
            raw = v0 + (v1 - v0) * frac

        return base_rate * raw if self._is_multiplier else raw

    def next_breakpoint(self, elapsed: float, duration: float) -> "float | None":
        i = bisect.bisect_right(self._times, elapsed + _EDGE_EPS)
        return self._times[i] if i < len(self._times) else None

    def average_rate(
        self, window: float, duration: float, base_rate: float, steps: int = 10_000
    ) -> float:
        return self._average_segments(window, duration, base_rate, self._times)

    def describe(self) -> str:
        mode = "multiplier" if self._is_multiplier else "absolute RPS"
        count = len(self._times)
        return f"csv ({self.filepath}, {count} point{'' if count == 1 else 's'}, {mode})"


# Built-in profile registry
_BUILTIN_PROFILES: dict[str, type[TrafficProfile]] = {
    "sine": SineProfile,
    "step": StepProfile,
    "sawtooth": SawtoothProfile,
    "square": SquareProfile,
    "spike": SpikeProfile,
    "business-hours": BusinessHoursProfile,
}


def parse_traffic_profile(spec: str) -> TrafficProfile:
    """Parse a --traffic-profile specification string.

    Formats:
        sine                           -- built-in with defaults
        sine:cycles=4,min=0.2          -- built-in with parameters
        csv:path/to/file.csv           -- CSV replay
        step:levels=100,500,1000,200   -- step with explicit RPS levels
    """
    # Split name:params
    if ":" in spec:
        name, params_str = spec.split(":", 1)
    else:
        name, params_str = spec, ""

    name = name.strip().lower()

    # CSV is special: everything after "csv:" is the filepath
    if name == "csv":
        if not params_str:
            raise ValueError("csv profile requires a file path: csv:path/to/file.csv")
        csv_profile = CsvProfile(params_str.strip())
        csv_profile.spec = spec
        return csv_profile

    if name not in _BUILTIN_PROFILES:
        available = ", ".join(sorted(list(_BUILTIN_PROFILES.keys()) + ["csv"]))
        raise ValueError(f"Unknown traffic profile: {name!r}. Available: {available}")

    cls = _BUILTIN_PROFILES[name]

    # Step profile: levels are comma-separated values, not key=value pairs
    if name == "step":
        levels_str = params_str
        if levels_str.lower().startswith("levels="):
            levels_str = levels_str[7:]
        if not levels_str.strip():
            raise ValueError("step profile requires levels: step:100,500,1000")
        levels = [float(x.strip()) for x in levels_str.split(",") if x.strip()]
        step_profile = StepProfile(levels=levels)
        step_profile.spec = spec
        return step_profile

    # Parse key=value params for all other profiles
    kwargs: dict[str, str] = {}
    if params_str:
        for part in params_str.split(","):
            if "=" not in part:
                raise ValueError(
                    f"Invalid parameter for {name} profile: {part.strip()!r} (expected key=value)"
                )
            k, v = part.split("=", 1)
            kwargs[k.strip()] = v.strip()

    # Map string params to constructor types
    typed_kwargs: dict[str, float] = {}
    param_aliases = {"min": "min_factor", "low": "low_factor"}
    for k, v in kwargs.items():
        key = param_aliases.get(k, k)
        try:
            typed_kwargs[key] = float(v)
        except ValueError:
            raise ValueError(f"Invalid parameter for {name} profile: {k}={v!r}")

    try:
        profile = cls(**typed_kwargs)
        profile.spec = spec
        return profile
    except TypeError as e:
        params = ", ".join(typed_kwargs) or "(none accepted)"
        raise ValueError(f"Invalid parameter(s) for {name} profile: {params} ({e})") from e


# ---------------------------------------------------------------------------
# Rate limiter
# ---------------------------------------------------------------------------


class RateLimiter:
    """Token-bucket-style rate limiter that distributes requests evenly over time.

    Supports a fixed rate, a linear ramp from *start_rate* to *end_rate*
    over *ramp_duration* seconds, or an arbitrary *traffic_profile*.
    """

    def __init__(
        self,
        rate: float,
        end_rate: float | None = None,
        ramp_duration: float | None = None,
        traffic_profile: TrafficProfile | None = None,
        duration: float | None = None,
        shard: tuple[int, int] = (0, 1),
    ):
        #: Node index and node count of a distributed run. The nodes share one
        #: schedule: node i of N takes slot i, i + N, i + 2N and so on, so
        #: together they release what a single limiter at the full rate would.
        self._shard_index, self._shard_count = shard
        self.start_rate = rate
        self.end_rate = end_rate
        self.ramp_duration = ramp_duration
        self.traffic_profile = traffic_profile
        self.duration = duration or 0.0
        self._start_time: float | None = None
        self._last_time: float = 0.0
        # Latest released schedule position and its interval. Waiters can
        # finish out of order or leave a reservation without a release.
        self._last_released_slot: tuple[float, float] | None = None
        # When requests were actually released, for send_span(). The scheduled
        # slot can run ahead of the clock (that is what makes a ramp follow its
        # curve), so a span taken from the schedule hides a client-bound run: one
        # connection at 100 rps asking for 20 requests "spans" 0.2 s on paper and
        # 1 s in reality. See send_span(). (#475)
        self._first_release: float | None = None
        self._last_release: float | None = None
        #: Largest gap between a slot's due time and the moment it was released:
        #: non-zero means the caller (the client) could not keep to the schedule.
        self._max_late: float = 0.0
        self.waits: int = 0  # how many times we actually slept
        self.exhausted = False  # no more slots in the measurement window

    def _current_rate(self, now: float) -> float:
        """Return the target RPS at the given monotonic time.

        Priority: traffic_profile > linear ramp > fixed start_rate.
        """
        # Traffic profile takes precedence
        if self.traffic_profile is not None:
            if self._start_time is None:
                return self.start_rate
            elapsed = now - self._start_time
            return self.traffic_profile.rate_at(elapsed, self.duration, self.start_rate)
        # Linear ramp fallback
        if self.end_rate is not None and self.ramp_duration and self.ramp_duration > 0:
            if self._start_time is None:
                return self.start_rate
            elapsed = now - self._start_time
            progress = min(elapsed / self.ramp_duration, 1.0)
            return self.start_rate + (self.end_rate - self.start_rate) * progress
        return self.start_rate

    def send_span(self) -> float | None:
        """Seconds the limiter spent releasing requests, or None if it released none.

        From the first release to the last plus one interval, so ``n`` requests
        at a steady ``r`` rps span ``n / r`` seconds. A request count run (``-n``)
        is measured over this, not over the wall clock: the clock also covers the
        wait for the last responses, which is the server's time and not the
        limiter's. Only released slots count. When the client falls behind, the
        actual release times keep the shortfall visible.

        On a node of a distributed run the span starts with the cluster's
        schedule, and the interval that closes it is one slot of the cluster, so
        the longest span of the nodes is the span of the cluster.
        """
        first, last = self._first_release, self._last_release
        slot = self._last_released_slot
        if first is None or last is None or slot is None:
            return None
        position, interval = slot
        if interval <= 0:
            # Only the immediate first request went out, so no gap was booked. At
            # a fixed rate it still fills one slot; without this a node with a
            # single request left the rate of the whole cluster unknown (#659).
            if self._is_flat() and self.start_rate > 0:
                return 1.0 / self.start_rate / self._shard_count
            return None
        if self._start_time is None:  # pragma: no cover - set with the first release
            return None
        closing = interval / self._shard_count
        scheduled = (position - self._start_time) + closing
        # The schedule is the answer while the limiter kept to it. If a slot was
        # released more than a slot late, the client could not keep up (one
        # connection, 20 requests at 100 rps: the schedule says 0.2 s, the sends
        # take 1 s) and the span the requests really took is what counts — that is
        # the shortfall `--fail-on-rate` has to see (#475). A few milliseconds of
        # scheduling jitter on a busy runner does not qualify.
        if self._max_late > interval:
            return (last - (self._start_time if self._shard_index else first)) + closing
        return scheduled

    async def _sleep(
        self,
        delay: float,
        stop_event: asyncio.Event | None,
    ) -> bool:
        """Sleep *delay* seconds; return False if *stop_event* fired first."""
        if stop_event is None:
            await asyncio.sleep(delay)
            return True
        if stop_event.is_set():
            return False
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=delay)
        except asyncio.TimeoutError:
            return True
        return False

    #: Longest stretch of unused schedule a late caller may still claim. A stalled
    #: server or a blocked loop leaves the schedule behind the clock; without a
    #: bound the whole backlog goes out at once when it clears, a burst that
    #: neither the rate nor a zero-rate phase allows (#475 review).
    _MAX_CREDIT = 0.1

    def _is_flat(self) -> bool:
        """True when the rate is one fixed number, so a slot is just ``1 / rate``."""
        if self.traffic_profile is not None:
            return False
        return not (self.end_rate is not None and self.ramp_duration and self.ramp_duration > 0)

    async def acquire(
        self,
        deadline: float | None = None,
        stop_event: asyncio.Event | None = None,
    ) -> bool:
        """Wait until the next request is allowed under the rate limit.

        Uses a token bucket approach: calculates the required interval between
        requests based on the current rate, and sleeps if the next request
        would arrive too early.

        Since asyncio runs in a single thread, state updates between await
        points are atomic -- no lock is needed.  The scheduled send time
        (``_last_time``) is advanced *before* sleeping so that concurrent
        coroutines each claim their own time slot without contention.

        Args:
            deadline: Monotonic time after which no request may be sent. A slot
                that falls at or past it is refused without being reserved.
            stop_event: When set, the wait ends early.

        Returns:
            True when the caller may send a request, False when the deadline
            was reached or *stop_event* fired and the caller must not send.
        """
        now = time.monotonic()
        if deadline is not None and now >= deadline:
            return False
        flat = self._is_flat()
        # Requests that must accrue before the next slot: one, except for the
        # first slot of a later node, which follows those of the nodes before it.
        need = 1.0
        if self._start_time is None:
            self._start_time = now
            self._last_time = now
            # The first request of a flat run goes out at once. A shaped run
            # does too, unless its curve is at 0 right now: then it takes its
            # slot like any other, so a profile that starts at 0 sends nothing
            # at t=0.
            if self._shard_index:
                need = self._shard_index / self._shard_count
            elif flat or self._current_rate(now) > 0:
                self._note_release(now)
                return True

        if flat:
            rate = self.start_rate
            # A fixed rate of 0 with no profile keeps its historical meaning of
            # "no rate limiting".
            if rate <= 0:
                self._note_release(now)
                return True
            interval = 1.0 / rate
            target = self._last_time + need * interval
            if deadline is not None and target >= deadline:
                self.exhausted = True
                return False
        else:
            # One slot is the point on the curve at which exactly one more
            # request has accrued since the previous slot, evaluated *along* the
            # curve and not at the rate that happens to hold when we ask. Booking
            # 1/rate(now) ahead made N connections reserve the next N seconds at
            # the starting rate, so a ramp was never followed (#475).
            found = self._advance_one_slot(self._last_time, deadline, need)
            # None: the curve gives no further slot before the deadline or the
            # end of the run (a zero tail). Refuse without reserving.
            if found is None or (deadline is not None and found >= deadline):
                self.exhausted = True
                return False
            target = found
            interval = max(target - self._last_time, 0.0) / need
        # Reserve our slot immediately so the next caller gets the slot after
        # ours -- there is no await between the read and the write. The schedule
        # follows the curve, so a caller that woke a little late leaves the
        # token it did not use for the next one, but only up to _MAX_CREDIT:
        # more than that is a stall, and sending the backlog at once would be a
        # burst, not the rate.
        position = max(target, now - self._MAX_CREDIT)
        self._last_time = position
        wait = target - now
        if wait > 0:
            self.waits += 1
            if not await self._sleep(wait, stop_event):
                return False
        self._max_late = max(self._max_late, now - target)
        self._note_release(position, interval)
        return True

    def _note_release(self, position: float, interval: float = 0.0) -> None:
        """Record the actual release time and the latest released slot."""
        now = time.monotonic()
        if self._first_release is None:
            self._first_release = now
        self._last_release = now
        if self._last_released_slot is None or position > self._last_released_slot[0]:
            self._last_released_slot = (position, interval)

    #: Sampling step of the slot search on a curved profile. Breakpoints of the
    #: profile cut it shorter, so it only has to follow the smooth parts finely.
    _SLOT_STEP = 0.02
    #: How far a search with neither a deadline nor a duration may look. A
    #: profile that ends at 0 then refuses instead of walking for ever.
    _NO_LIMIT_HORIZON = 30.0

    def _next_breakpoint(self, t: float) -> float | None:
        """Next absolute time after *t* where the rate jumps or bends, if known."""
        start = self._start_time if self._start_time is not None else t
        elapsed = t - start
        if self.traffic_profile is not None:
            nxt = self.traffic_profile.next_breakpoint(elapsed, self.duration)
        elif self.ramp_duration and elapsed < self.ramp_duration - _EDGE_EPS:
            nxt = self.ramp_duration
        else:
            nxt = None
        return None if nxt is None else start + nxt

    def _advance_one_slot(
        self, t0: float, deadline: float | None = None, need: float = 1.0
    ) -> float | None:
        """Time at which *need* more requests have accrued after *t0*, along the curve.

        Integrates the rate segment by segment until the accumulated tokens reach
        *need*. A segment ends at the next breakpoint of the profile, so a zero phase
        ends and a short spike starts at the right time. A stretch at zero accrues
        nothing and is crossed with growing steps (a custom profile that reports
        no breakpoints is bisected back to where the rate returned).

        Returns None when no slot falls before *deadline*, before the end of the
        run (``duration``) or, with neither known, within ``_NO_LIMIT_HORIZON``:
        the caller then refuses. The search never walks past that limit, so a
        profile ending at 0 cannot hang the event loop (#475 review).
        """
        start = self._start_time if self._start_time is not None else t0
        limit = math.inf if deadline is None else deadline
        if self.duration:
            limit = min(limit, start + self.duration)
        if math.isinf(limit):
            limit = t0 + self._NO_LIMIT_HORIZON
        profile = self.traffic_profile
        # A ramp, and every profile made of straight lines, is solved one whole
        # segment at a time; a curved one is sampled.
        linear = profile is None or profile.piecewise_linear
        step = math.inf if linear else self._SLOT_STEP
        # A profile that names no breakpoints (a smooth curve, a custom class)
        # may still hide an edge inside a step, so its steps are checked at both
        # ends. Profiles that name their breakpoints cannot.
        blind = profile is not None and (
            type(profile).next_breakpoint is TrafficProfile.next_breakpoint
        )
        t = t0
        h = step
        zero_run = False  # the last step was skipped as zero without a breakpoint
        while t < limit:
            nb = self._next_breakpoint(t)
            end = t + h
            cut = nb is not None and nb < end
            if cut:
                end = nb  # type: ignore[assignment]
            # An elapsed breakpoint can round back to t on the absolute clock.
            # Cross it by one representable tick before looking up the next phase.
            if end <= t:
                t = math.nextafter(t, limit)
                continue
            if end > limit:
                end = limit
                cut = True
            mid = 0.5 * (t + end)
            # Where the end of the step is checked for a hidden edge. Just before the
            # limit: a profile need not have a rate at the very end of the run.
            probe = max(mid, end - _PROBE_MARGIN) if end == limit else end
            rate = self._current_rate(mid)
            if rate > 0 and zero_run:
                # The rate came back inside a long skipped step: find where.
                t, h, zero_run = self._edge(t, mid), step, False
                continue
            if rate <= 0:
                if blind and not zero_run and self._current_rate(t) > 0:
                    # The rate fell to 0 before the middle of the step.
                    end = self._edge(t, mid)
                    rate = self._current_rate(0.5 * (t + end))
                    if rate > 0:
                        tokens = rate * (end - t)
                        if tokens >= need:
                            return self._slot_in_segment(t, end, rate, need)
                        need -= tokens
                    t, h, zero_run = end, step, True
                    continue
                if blind and self._current_rate(probe) > 0:
                    t, h, zero_run = self._edge(mid, probe), step, False
                    continue
                zero_run = not cut
                h = step if cut else min(h * 2.0, 3600.0)
                t = end
                continue
            if blind and self._current_rate(probe) <= 0:
                end = self._edge(mid, probe)
                rate = self._current_rate(0.5 * (t + end))
            tokens = rate * (end - t)
            if tokens >= need:
                return self._slot_in_segment(t, end, rate, need)
            need -= tokens
            t = end
            h = step
        return None

    def _slot_in_segment(self, t: float, end: float, mid_rate: float, need: float) -> float:
        """When *need* tokens have accrued between *t* and *end*.

        The rate is taken as a straight line through the segment. Using its
        middle value alone put every slot as if the curve ran half a segment
        early: a rising slope sent too much and a falling one too little.
        """
        span = end - t
        slope = (mid_rate - self._current_rate(t + 0.25 * span)) / (0.25 * span)
        r0 = max(mid_rate - slope * 0.5 * span, 0.0)
        # r0 * x + slope * x**2 / 2 = need, in the form without cancellation.
        total = r0 + math.sqrt(max(r0 * r0 + 2.0 * slope * need, 0.0))
        return t + min(2.0 * need / total, span) if total > 0 else end

    def _edge(self, lo: float, hi: float) -> float:
        """Where the rate changes between *lo* and *hi*, which differ in sign.

        The curve is at 0 on one side and above 0 on the other; bisect to a
        microsecond. Used only where a profile did not name its breakpoints.
        """
        up = self._current_rate(hi) > 0
        while hi - lo > 1e-6:
            m = 0.5 * (lo + hi)
            if (self._current_rate(m) > 0) == up:
                hi = m
            else:
                lo = m
        return hi if up else lo
