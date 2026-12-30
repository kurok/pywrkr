"""Data feeders: CSV/JSON row sources that make each request different.

A scenario declares named data sets; each virtual user draws one row per data
set at the start of every iteration and references its columns as
``${dataset.column}``. That is what turns "1000 loops of one identical request"
into "1000 different users logging in".

Rows are read into memory once at startup — see :data:`FEEDER_ROW_WARN_LIMIT`
for the practical bound. Streaming very large files is deliberately out of
scope.
"""

from __future__ import annotations

import json
import logging
import os
import random
from collections.abc import Iterator
from contextlib import closing
from dataclasses import dataclass, field

from pywrkr.input_files import iter_csv, read_input_text
from pywrkr.templating import TemplateFunctions, stringify

logger = logging.getLogger(__name__)

__all__ = [
    "FEEDER_STRATEGIES",
    "DataRuntime",
    "Feeder",
    "FeederCursor",
    "load_feeder",
    "shard_rows",
    "validate_unique_capacity",
]

#: How rows are handed out. ``loop`` wraps around forever; ``sequential`` and
#: ``unique`` consume each row at most once and stop the user when spent;
#: ``random`` picks uniformly with replacement.
FEEDER_STRATEGIES = ("loop", "sequential", "random", "unique")

#: Strategies under which a row is used at most once for the whole run. These
#: are the ones whose cursor can run dry, and the ones that have to be sharded
#: across nodes in distributed mode to stay globally unique.
CONSUMING_STRATEGIES = ("sequential", "unique")

#: Rows beyond this count draw a warning: everything is held in memory, so a
#: multi-million-row feeder is a footgun rather than a feature.
FEEDER_ROW_WARN_LIMIT = 1_000_000


@dataclass(frozen=True)
class Feeder:
    """A named data set: the rows themselves plus how they are handed out."""

    name: str
    strategy: str
    rows: tuple[dict[str, str], ...]
    source: str = ""  # file path, kept for error messages

    @property
    def fields(self) -> tuple[str, ...]:
        """Column names, taken from the first row."""
        return tuple(self.rows[0]) if self.rows else ()

    @property
    def consumes_rows(self) -> bool:
        """True when each row is used at most once for the whole run."""
        return self.strategy in CONSUMING_STRATEGIES


class FeederCursor:
    """Hands out rows for one data set according to its strategy.

    One cursor per data set per process, shared by every virtual user — that
    sharing is what makes ``unique`` actually unique rather than unique-per-user.
    """

    __slots__ = ("feeder", "_index", "_exhausted")

    def __init__(self, feeder: Feeder) -> None:
        self.feeder = feeder
        self._index = 0
        self._exhausted = False

    @property
    def exhausted(self) -> bool:
        """True after an attempt to get a row finds none available."""
        return self._exhausted

    def _check_available(self) -> bool:
        """Check for a row without drawing it, recording exhaustion if unavailable."""
        rows = self.feeder.rows
        if not rows or (
            self.feeder.strategy not in ("random", "loop") and self._index >= len(rows)
        ):
            self._exhausted = True
            return False
        return True

    def next_row(self) -> "dict[str, str] | None":
        """Return the next row, or None when the feeder has no row to give."""
        if not self._check_available():
            return None
        rows = self.feeder.rows
        if self.feeder.strategy == "random":
            return random.choice(rows)
        if self.feeder.strategy == "loop":
            row = rows[self._index % len(rows)]
            self._index += 1
            return row
        # sequential / unique: never reuse a row.
        row = rows[self._index]
        self._index += 1
        return row


@dataclass
class DataRuntime:
    """The run's data-driven state, shared by every virtual user.

    Holds one cursor per data set plus the generator functions, so
    ``${dataset.field}`` draws from a shared pool and ``counter()`` is monotonic
    across the whole run.
    """

    cursors: dict[str, FeederCursor] = field(default_factory=dict)
    functions: TemplateFunctions = field(default_factory=TemplateFunctions)

    @classmethod
    def for_feeders(cls, feeders: "dict[str, Feeder] | None") -> "DataRuntime":
        """Build a runtime with a fresh cursor per feeder."""
        return cls(cursors={name: FeederCursor(f) for name, f in (feeders or {}).items()})

    def next_rows(self) -> "dict[str, dict[str, str]] | None":
        """Draw one row per data set for a user's next iteration.

        Returns None if any data set has no row available. In that case, no
        feeder advances.
        """
        # Report the first unavailable feeder and draw only on a successful check.
        if not all(cursor._check_available() for cursor in self.cursors.values()):
            return None

        rows: dict[str, dict[str, str]] = {}
        for name, cursor in self.cursors.items():
            row = cursor.next_row()
            if row is None:
                return None
            rows[name] = row
        return rows

    @property
    def exhausted_feeders(self) -> tuple[str, ...]:
        """Names of data sets that ran out of rows during the run."""
        return tuple(name for name, cursor in self.cursors.items() if cursor.exhausted)


# ---------------------------------------------------------------------------
# Loading
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _JsonNumber:
    text: str
    type_name: str


def _parse_json_int(text: str) -> _JsonNumber:
    # Keep the interpreter's integer digit limit that json.loads uses by default.
    int(text)
    return _JsonNumber(text, "int")


def _json_type_name(value: object) -> str:
    return value.type_name if isinstance(value, _JsonNumber) else type(value).__name__


def _row_from_mapping(raw: object, source: str, index: int) -> dict[str, str]:
    """Coerce one parsed record into a flat row of strings."""
    if not isinstance(raw, dict):
        raise ValueError(
            f"{source}: record {index} must be an object, got {_json_type_name(raw)}; "
            f"a JSON data file must be a list of flat objects"
        )
    row: dict[str, str] = {}
    for key, value in raw.items():
        if not isinstance(key, str) or not key.strip():
            raise ValueError(f"{source}: record {index} has an empty field name")
        if isinstance(value, (dict, list)):
            raise ValueError(
                f"{source}: record {index} field {key!r} is {type(value).__name__}; "
                f"data rows must be flat -- nested values are not addressable as "
                f"${{name.field}}"
            )
        row[key] = value.text if isinstance(value, _JsonNumber) else stringify(value)
    if not row:
        raise ValueError(f"{source}: record {index} is empty")
    return row


def _load_json_rows(text: str, source: str) -> list[dict[str, str]]:
    try:
        data = json.loads(
            text,
            parse_int=_parse_json_int,
            parse_float=lambda token: _JsonNumber(token, "float"),
        )
    except ValueError as exc:
        raise ValueError(f"{source}: not valid JSON: {exc}") from None
    if not isinstance(data, list):
        raise ValueError(
            f"{source}: must contain a JSON array of objects, got {_json_type_name(data)}"
        )
    return [_row_from_mapping(raw, source, i) for i, raw in enumerate(data)]


def _load_csv_rows(text: str, source: str) -> list[dict[str, str]]:
    # The text as it is, not text.splitlines().
    #
    # The reader handles RFC 4180 quoted fields that span lines, but only if it
    # sees the line terminators. splitlines() removes them, so an address or a
    # JSON body exported from a spreadsheet silently arrived as "line1line2" --
    # no error, just quietly wrong data fed into the run.
    #
    # splitlines() also breaks on U+2028, U+2029, \x1c-\x1e and \x85, which are
    # ordinary characters inside a quoted field. Those produced a "line N has 1
    # value(s)" error that pointed at nothing a reader could see.
    with closing(iter_csv(text, source, whitespace_as_blank=True)) as records:
        return _rows_from_records(records, source)


def _rows_from_records(
    records: "Iterator[tuple[int, list[str]]]", source: str
) -> list[dict[str, str]]:
    header = next((values for _, values in records if values), None)
    if header is None:
        raise ValueError(f"{source}: file is empty; a CSV data file needs a header row")

    header = [name.strip() for name in header]
    if not any(header):
        raise ValueError(f"{source}: header row is blank")
    blank = [i for i, name in enumerate(header) if not name]
    if blank:
        raise ValueError(
            f"{source}: header column(s) {', '.join(str(i + 1) for i in blank)} have no name"
        )
    duplicates = sorted({name for name in header if header.count(name) > 1})
    if duplicates:
        raise ValueError(f"{source}: duplicate header column(s) {', '.join(duplicates)}")

    rows: list[dict[str, str]] = []
    for line_num, values in records:
        if not values:
            continue  # tolerate blank lines, including a trailing newline
        if len(values) != len(header):
            # The line number, not a counter: a record spanning several lines
            # advances the file by more than one, and a counter would name the
            # wrong line in the error.
            raise ValueError(
                f"{source}: line {line_num} has {len(values)} value(s) but the header "
                f"declares {len(header)}"
            )
        rows.append(dict(zip(header, values)))
    return rows


def load_feeder(name: str, path: str, strategy: str = FEEDER_STRATEGIES[0]) -> Feeder:
    """Read a CSV or JSON data file into a :class:`Feeder`.

    The format is chosen by extension; anything that is not ``.json`` is read as
    CSV, where the header row supplies the field names.

    Args:
        name: Data-set name, referenced as ``${name.field}``.
        path: Path to the ``.csv`` or ``.json`` file.
        strategy: One of :data:`FEEDER_STRATEGIES`.

    Raises:
        ValueError: Unknown strategy or name, or the file is unreadable, empty, or
            malformed. Everything is reported here, at startup, rather than
            mid-run.
    """
    from pywrkr.templating import is_valid_var_name

    if not is_valid_var_name(name):
        raise ValueError(
            f"data set name {name!r} is not a valid ${{name.field}} identifier "
            f"(letters, digits and underscore; must not start with a digit)"
        )
    if strategy not in FEEDER_STRATEGIES:
        raise ValueError(
            f"data set {name!r}: unknown strategy {strategy!r}; "
            f"expected one of {', '.join(FEEDER_STRATEGIES)}"
        )
    try:
        text = read_input_text(path, f"data set {name!r}: file", newline="")
    except OSError as exc:
        raise ValueError(str(exc)) from None
    if not text.strip():
        raise ValueError(f"data set {name!r}: file is empty: {path}")

    source = f"data set {name!r} ({path})"
    if os.path.splitext(path)[1].lower() == ".json":
        rows = _load_json_rows(text, source)
    else:
        rows = _load_csv_rows(text, source)

    if not rows:
        raise ValueError(f"{source}: header row present but no data rows")

    fields = set(rows[0])
    for i, row in enumerate(rows[1:], start=1):
        if set(row) != fields:
            missing = ", ".join(sorted(fields - set(row))) or "none"
            extra = ", ".join(sorted(set(row) - fields)) or "none"
            raise ValueError(
                f"{source}: record {i} has different fields than the first "
                f"(missing: {missing}; unexpected: {extra})"
            )

    if len(rows) > FEEDER_ROW_WARN_LIMIT:
        logger.warning(
            "%s: %d rows held in memory (over the %d-row guideline); consider a smaller sample",
            source,
            len(rows),
            FEEDER_ROW_WARN_LIMIT,
        )

    logger.debug("Loaded %s: %d rows, strategy=%s", source, len(rows), strategy)
    return Feeder(name=name, strategy=strategy, rows=tuple(rows), source=path)


# ---------------------------------------------------------------------------
# Startup capacity check and distributed sharding
# ---------------------------------------------------------------------------


def validate_unique_capacity(
    feeders: "dict[str, Feeder] | None",
    users: "int | None",
    num_requests: "int | None",
    steps: int,
    nodes: int = 1,
) -> None:
    """Fail before the run starts if a ``unique`` data set is too small.

    ``unique`` promises every row is used at most once, so a run that needs more
    iterations than there are rows cannot deliver the load it was asked for.
    Catching that here beats discovering it as a mysteriously short run.

    The demand we can actually predict is checked: one row per virtual user for
    their first iteration, and — when ``-n`` fixes the request count — one row
    per iteration needed to reach it. A duration-based run has no predictable
    iteration count, so only the per-user floor applies. With fewer requests
    than users, only that many users need a row.

    Args:
        feeders: The scenario's data sets.
        users: Virtual users on each node: ``-u``, or else the connection count.
        num_requests: Total request budget, if in request-count mode.
        steps: Steps per scenario iteration (used to convert requests to iterations).
        nodes: Worker nodes the rows will be split across in distributed mode.

    Raises:
        ValueError: A ``unique`` data set has fewer rows than the run needs.
    """
    concurrent = max(1, users or 1) * max(1, nodes)
    if num_requests is not None:
        concurrent = min(concurrent, max(1, num_requests))
    needed = concurrent
    if num_requests is not None and steps > 0:
        # Requests and rows both give their remainder to the first nodes.
        # Round up partial iterations on each node separately. The two shard
        # sizes differ by at most one request, hence by at most one row too.
        nodes = max(1, nodes)
        base, extra = divmod(num_requests, nodes)
        per_node = (base + steps - 1) // steps
        iterations = (nodes - extra) * per_node + extra * (base // steps + 1)
        needed = max(needed, iterations)

    for name, feeder in (feeders or {}).items():
        if feeder.strategy != "unique":
            continue
        if len(feeder.rows) < needed:
            detail = f"{concurrent} concurrent user(s)"
            if num_requests is not None and steps > 0:
                detail += f" and {needed} iteration(s) to reach -n {num_requests}"
            raise ValueError(
                f"data set {name!r} has {len(feeder.rows)} row(s) but strategy 'unique' "
                f"needs at least {needed} for {detail}. Add rows, lower the load "
                f"(-u, or -c without -u), or use strategy 'loop'."
            )


def shard_rows(rows: "tuple[dict[str, str], ...]", index: int, count: int) -> tuple:
    """Return node *index*'s contiguous slice of *rows* out of *count* nodes.

    Splitting the rows up front is what keeps ``unique`` globally unique in
    distributed mode: each node consumes a disjoint range, so no row can be
    handed out twice. Earlier nodes take the extra rows when the split is uneven.
    """
    if count <= 1:
        return rows
    total = len(rows)
    base, remainder = divmod(total, count)
    start = index * base + min(index, remainder)
    size = base + (1 if index < remainder else 0)
    return rows[start : start + size]
