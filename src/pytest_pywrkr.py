"""pytest integration: performance assertions as ordinary tests.

Performance testing usually lives in its own silo, runs rarely, and rots.
Being pure Python is pywrkr's structural advantage over wrk/k6/Gatling, and
this is what cashes it in: an SLO becomes a test in the suite that already
exists, failing a PR the way a unit test does.

    @pytest.mark.pywrkr(url="/health", connections=20, duration=10,
                        thresholds=["p95 < 200ms"])
    def test_health_meets_slo(pywrkr_result):
        assert pywrkr_result.error_rate < 1.0

Two things shape the design:

* **Benchmarks are real load.** Marked tests skip unless ``--pywrkr-run`` is
  given, so a developer running ``pytest`` does not unknowingly put 50
  connections on a shared staging host. The skip reason says how to opt in.
* **The plugin costs nothing to have installed.** pytest imports every
  registered plugin at startup, in every project that has pywrkr installed.
  So this is a top-level module rather than ``pywrkr.pytest_plugin``: any
  module under ``pywrkr.`` would pull in the package ``__init__`` and its whole
  public API, about 90ms on every pytest run of a project that never
  benchmarks anything. Nothing but pytest is imported at module scope; the
  benchmark runner is imported inside the fixture that needs it.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import pytest

if TYPE_CHECKING:  # pragma: no cover - typing only
    from pywrkr.api import Result

__all__ = [
    "BenchRecord",
    "PywrkrPlugin",
    "format_summary",
    "json_filename",
    "resolve_target",
    "xdist_worker_count",
]

#: ini keys, each the lower-cased name of the Config field it defaults.
_INI_OPTIONS = (
    ("pywrkr_base_url", "Base URL prepended to a relative benchmark target"),
    ("pywrkr_duration", "Default benchmark duration in seconds"),
    ("pywrkr_connections", "Default number of connections"),
)

#: Where a breached-threshold message waits between fixture setup and the call
#: phase that reports it.
_BREACH_KEY: "pytest.StashKey[str]" = pytest.StashKey()

#: Everything that can end a benchmark in the hook, which must not raise itself.
#: pytest's fail and skip are no subclasses of Exception.
_BENCHMARK_ENDS = (Exception, KeyboardInterrupt, pytest.fail.Exception, pytest.skip.Exception)

#: Set once the test has started a benchmark.
_MEASURED_KEY: "pytest.StashKey[bool]" = pytest.StashKey()

_SKIP_REASON = "pywrkr benchmarks put real load on the target; pass --pywrkr-run to execute them"

#: Characters that are legal in a pytest node id but not in a filename.
_UNSAFE_IN_FILENAME = re.compile(r"[^A-Za-z0-9._-]+")


@dataclass
class BenchRecord:
    """One benchmark a test ran, kept for the terminal summary."""

    nodeid: str
    url: str
    result: "Result"

    @property
    def name(self) -> str:
        """The test's own name, without the file path that prefixes the node id."""
        return self.nodeid.rsplit("::", 1)[-1]

    @property
    def verdict(self) -> str:
        # Not exit_code: an export-only failure (exit 4) does not fail a test.
        failed = not self.result.passed or self.result.all_failed or _run_problems(self.result)
        return "FAIL" if failed else "PASS"

    @property
    def breaches(self) -> list:
        return [v for v in self.result.thresholds if not v.passed]


def _run_problems(result: "Result") -> list[str]:
    """Why the run itself failed, apart from thresholds and failed requests.

    Together with those two, this is all that makes ``Result.exit_code`` 1 or 2.
    """
    problems = []
    if result.crashed_workers:
        problems.append(f"{result.crashed_workers} connection(s) or virtual user(s) crashed")
    rate = result.to_dict().get("rate_verdict") or {}
    if rate.get("floor_failed"):
        text = "the request rate is below the fail_on_rate floor"
        if {"achieved_rps", "target_rps", "fail_on_rate"} <= rate.keys():
            text += (
                f" ({rate['achieved_rps']:g} of {rate['target_rps']:g} req/s, "
                f"floor {rate['fail_on_rate']:g}%)"
            )
        problems.append(text)
    return problems


def resolve_target(url: str, base_url: "str | None") -> str:
    """Join a benchmark target with the configured base URL.

    A relative target is the common case in a test suite -- the host is a
    per-environment detail, the path is what the test is about -- so
    ``pywrkr_base_url`` supplies the former and the test names the latter.
    An absolute URL always wins, so one test can point somewhere else.
    """
    __tracebackhide__ = True  # keep the raw target out of pytest tracebacks
    if re.match(r"[A-Za-z][A-Za-z0-9+.-]*://", url):
        return url
    if not base_url:
        # Imported here: this module must not import pywrkr at the top level.
        from pywrkr.config import loggable_url

        raise pytest.UsageError(
            f"pywrkr: {loggable_url(url, keep_query_names=True)!r} is relative "
            "and no base URL is configured. "
            "Set `pywrkr_base_url` in your pytest ini file or use an absolute URL."
        )
    return f"{base_url.rstrip('/')}/{url.lstrip('/')}"


def json_filename(nodeid: str) -> str:
    """Turn a pytest node id into a safe, unique JSON filename."""
    stem = _UNSAFE_IN_FILENAME.sub("-", nodeid).strip("-")
    import hashlib

    digest = hashlib.sha256(nodeid.encode()).hexdigest()[:10]
    return f"{(stem or 'benchmark')[:180]}-{digest}.json"


def format_summary(records: "list[BenchRecord]") -> list[str]:
    """Render the summary table, as a list of lines.

    Separate from the terminal writer so its exact shape can be tested without
    driving pytest's reporting machinery.
    """
    if not records:
        return []
    name_width = max(len("Test"), max(len(r.name) for r in records))
    header = (
        f"{'Test':<{name_width}}  {'Requests':>9}  {'Req/s':>9}  "
        f"{'p50':>9}  {'p95':>9}  {'p99':>9}  {'Errors':>7}  Verdict"
    )
    lines = [header, "-" * len(header)]
    for record in records:
        result = record.result
        pct = result.percentiles
        lines.append(
            f"{record.name:<{name_width}}  "
            f"{result.total_requests:>9,}  "
            f"{result.requests_per_sec:>9,.1f}  "
            f"{_ms(pct.p50):>9}  {_ms(pct.p95):>9}  {_ms(pct.p99):>9}  "
            f"{result.error_rate:>6.2f}%  {record.verdict}"
        )
        for verdict in record.breaches:
            lines.append(f"{'':<{name_width}}    breached: {verdict.expression}")
        if result.all_failed:
            lines.append(f"{'':<{name_width}}    every request failed")
        for problem in _run_problems(result):
            lines.append(f"{'':<{name_width}}    {problem}")
    return lines


def _format_metric(verdict) -> str:
    """Render a threshold's measured value in the unit its metric is in."""
    from pywrkr.compare import format_metric

    return format_metric(verdict.metric, verdict.actual)


def _ms(seconds: float) -> str:
    if seconds >= 1:
        return f"{seconds:.3f}s"
    return f"{seconds * 1000:.2f}ms"


class PywrkrPlugin:
    """Collects what every benchmark did, then reports it once at the end."""

    def __init__(self, config: pytest.Config) -> None:
        self.config = config
        self.records: list[BenchRecord] = []
        #: The summary lines of an xdist worker, which has no terminal.
        self.worker_lines: list[str] = []

    # -- collection --------------------------------------------------------

    def record(self, nodeid: str, url: str, result: "Result") -> None:
        self.records.append(BenchRecord(nodeid=nodeid, url=url, result=result))
        json_dir = self.config.getoption("pywrkr_json")
        if json_dir:
            self._write_json(json_dir, nodeid, result)

    def _write_json(self, directory: str, nodeid: str, result: "Result") -> None:
        os.makedirs(directory, exist_ok=True)
        path = os.path.join(directory, json_filename(nodeid))
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(result.to_dict(), handle, indent=2)

    # -- reporting ---------------------------------------------------------

    def pytest_sessionfinish(self) -> None:
        """In an xdist worker (``-n 1``), hand the summary to the main process."""
        output = getattr(self.config, "workeroutput", None)
        if output is not None and self.records:
            output["pywrkr_summary"] = format_summary(self.records)

    @pytest.hookimpl(optionalhook=True)
    def pytest_testnodedown(self, node: Any) -> None:
        """An xdist worker has ended: take its summary."""
        self.worker_lines += (getattr(node, "workeroutput", None) or {}).get("pywrkr_summary", [])

    def pytest_terminal_summary(self, terminalreporter) -> None:
        lines = format_summary(self.records) if self.records else self.worker_lines
        if not lines:
            return
        terminalreporter.write_sep("=", "pywrkr benchmarks")
        for line in lines:
            terminalreporter.write_line(line)


# ---------------------------------------------------------------------------
# Hooks
# ---------------------------------------------------------------------------


def pytest_addoption(parser: pytest.Parser) -> None:
    group = parser.getgroup("pywrkr", "performance benchmarking")
    group.addoption(
        "--pywrkr-run",
        action="store_true",
        default=False,
        help="Actually run pywrkr benchmarks. Without it they skip, because "
        "they put real load on the target.",
    )
    group.addoption(
        "--pywrkr-json",
        action="store",
        default=None,
        metavar="DIR",
        help="Write each benchmark's JSON results into DIR, for `pywrkr compare`",
    )
    for name, help_text in _INI_OPTIONS:
        parser.addini(name, help_text, default=None)


def xdist_worker_count(config: pytest.Config) -> int:
    """How many xdist workers this session will use, 0 when xdist is not in play.

    Read defensively: xdist may not be installed. The controller and its workers
    must agree on the number: when only a worker refuses to start, xdist replaces
    it with another one that refuses too, without end (#681).
    """
    if hasattr(config, "workerinput"):
        return config.workerinput.get("workercount", 2)
    # xdist turns -n and --maxprocesses into --tx, which can also be given directly.
    specs = config.getoption("tx", default=None)
    if specs and config.getoption("dist", default="no") != "no":
        counts = [re.match(r"(\d+)\*", spec) for spec in specs]
        return sum(int(count[1]) if count else 1 for count in counts)
    count = config.getoption("numprocesses", default=None)
    if count in (None, 0, "0", "no"):
        return 0
    if isinstance(count, int):
        return count
    return 2  # "auto" / "logical" -- more than one, which is all that matters.


def pytest_configure(config: pytest.Config) -> None:
    if config.getoption("pywrkr_run", default=False) and xdist_worker_count(config) > 1:
        # Not a plumbing limitation. Load tests running beside each other
        # contend for the same CPU, sockets and target: four workers each
        # opening 50 connections put 200 on the host while each reports 50, so
        # every number produced would be wrong in a way nothing downstream
        # could detect. Refusing is the only honest option.
        raise pytest.UsageError(
            "pywrkr: --pywrkr-run cannot be combined with pytest-xdist workers that run "
            "in parallel. Benchmarks "
            "running in parallel contend for CPU and for the target, so the numbers "
            "they report are not the load they think they applied. Run the "
            "benchmarks in their own non-parallel invocation, e.g. "
            "`pytest -p no:xdist --pywrkr-run -m pywrkr`."
        )
    config.addinivalue_line(
        "markers",
        "pywrkr(url, **options): run a pywrkr benchmark for this test and expose "
        "it as the `pywrkr_result` fixture. Options are Config fields, plus "
        "`thresholds` as a list of expressions.",
    )
    config.pluginmanager.register(PywrkrPlugin(config), "pywrkr-plugin")


@pytest.hookimpl(tryfirst=True)
def pytest_runtest_setup(item: pytest.Item) -> None:
    """Forget an earlier attempt: a plugin may run the same item again."""
    if _BREACH_KEY in item.stash:
        del item.stash[_BREACH_KEY]
    if _MEASURED_KEY in item.stash:
        del item.stash[_MEASURED_KEY]


def _must_still_run(item: pytest.Item, outcome: Any) -> bool:
    """Whether *item* declares a benchmark, passed so far, and has not run any."""
    marker = item.get_closest_marker("pywrkr")
    return (
        marker is not None
        and bool(marker.args or "url" in marker.kwargs)  # else it is only a label
        and isinstance(item, pytest.Function)  # not a doctest
        and outcome.excinfo is None
        and not getattr(item, "_excinfo", None)  # where unittest keeps a failure or a skip
        and _MEASURED_KEY not in item.stash
    )


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_call(item: pytest.Item):
    """Turn a recorded threshold breach into a test failure.

    The benchmark necessarily runs during fixture setup, but a breached SLO is
    a failing test rather than a broken one, and it should read that way in the
    report.

    The breach takes precedence over anything the body raised: it happened
    first, and an assertion that fails after the SLO was already missed is
    usually downstream of it. Reporting the body's complaint instead would bury
    the actual finding. Ctrl-C and ``pytest.exit()`` are not about the test: pytest
    has to see them to stop the session.
    """
    outcome = yield
    if outcome.excinfo and issubclass(
        outcome.excinfo[0], (KeyboardInterrupt, pytest.exit.Exception)
    ):
        return
    if _must_still_run(item, outcome):
        # The marker declares a benchmark. Without one the test would pass and
        # nothing would have been measured. Only now is it known that the test
        # has not run one, because it can ask for the fixtures dynamically.
        try:
            item._request.getfixturevalue("pywrkr_result")  # type: ignore[attr-defined]
        except _BENCHMARK_ENDS as e:
            outcome.force_exception(e)
            return
    message = item.stash.get(_BREACH_KEY, None)
    if message is not None:
        outcome.force_exception(pytest.fail.Exception(message))


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """Skip benchmarks unless they were asked for.

    A test suite is run casually and often; a load test is neither. Opting in
    is what keeps `pytest` from quietly becoming a denial of service against
    whatever the base URL points at.
    """
    if config.getoption("pywrkr_run"):
        return
    skip = pytest.mark.skip(reason=_SKIP_REASON)
    for item in items:
        if item.get_closest_marker("pywrkr") or "pywrkr_bench" in getattr(item, "fixturenames", ()):
            item.add_marker(skip)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@dataclass
class _Defaults:
    """ini-file defaults, resolved once per session."""

    base_url: "str | None" = None
    options: dict[str, Any] = field(default_factory=dict)


@pytest.fixture(scope="session")
def _pywrkr_defaults(pytestconfig: pytest.Config) -> _Defaults:
    defaults = _Defaults(base_url=pytestconfig.getini("pywrkr_base_url") or None)
    duration = pytestconfig.getini("pywrkr_duration")
    connections = pytestconfig.getini("pywrkr_connections")
    if duration:
        defaults.options["duration"] = float(duration)
    if connections:
        defaults.options["connections"] = int(connections)
    return defaults


@pytest.fixture
def pywrkr_bench(request: pytest.FixtureRequest, _pywrkr_defaults: _Defaults):
    """Run a benchmark from inside a test and get a :class:`~pywrkr.Result`.

    ::

        def test_health(pywrkr_bench):
            result = pywrkr_bench("/health", connections=20, duration=10)
            assert result.percentiles.p95 < 0.2

    Every call is recorded for the end-of-run summary and, with
    ``--pywrkr-json DIR``, written out for ``pywrkr compare``.
    """
    # Dynamic getfixturevalue calls are invisible at collection time.
    if not request.config.getoption("pywrkr_run"):
        pytest.skip(_SKIP_REASON)

    plugin = request.config.pluginmanager.get_plugin("pywrkr-plugin")
    if plugin is None:  # pragma: no cover - pytest_configure always registers it
        raise pytest.UsageError("pywrkr: the plugin is not registered")

    def bench(url: str, **kwargs: Any) -> "Result":
        # Imported here, not at module scope: the plugin loads in every pytest
        # run of any project that has pywrkr installed, and should cost nothing
        # until a test actually asks for a benchmark.
        from pywrkr.api import run

        target = resolve_target(url, _pywrkr_defaults.base_url)
        options = {**_pywrkr_defaults.options, **kwargs}
        if kwargs.get("num_requests") is not None and "duration" not in kwargs:
            # Like run(): a count-only benchmark has no time limit unless it asks for one.
            options.pop("duration", None)
        request.node.stash[_MEASURED_KEY] = True
        result = run(target, **options)
        plugin.record(request.node.nodeid, target, result)
        return result

    return bench


@pytest.fixture
def pywrkr_result(request: pytest.FixtureRequest, pywrkr_bench) -> "Result":
    """The result of the benchmark declared by ``@pytest.mark.pywrkr``.

    A breached threshold fails the test here, naming the metric, the bound and
    what was actually measured. So does a run where every request failed, a worker
    crashed or the rate was below ``fail_on_rate`` -- so a declarative SLO needs no assert of its
    own, and a failure reads as a performance failure rather than as an
    assertion on an opaque number.
    """
    marker = request.node.get_closest_marker("pywrkr")
    if marker is None:
        raise pytest.UsageError(
            "The `pywrkr_result` fixture requires a @pytest.mark.pywrkr(...) marker "
            "on the test. Use the `pywrkr_bench` fixture to run a benchmark directly."
        )

    options = dict(marker.kwargs)
    url = options.pop("url", None)
    if url is None:
        if not marker.args:
            raise pytest.UsageError("@pytest.mark.pywrkr requires a `url` (positional or keyword)")
        url = marker.args[0]

    from pywrkr.config import loggable_url

    shown_url = loggable_url(str(url), keep_query_names=True)
    result = pywrkr_bench(url, **options)
    problems = _run_problems(result)
    if problems:
        request.node.stash[_BREACH_KEY] = f"pywrkr: {'; '.join(problems)} for {shown_url}"
    if result.passed and result.all_failed:
        top = ", ".join(
            f"{name} x{count}"
            for name, count in sorted(result.error_types.items(), key=lambda kv: -kv[1])[:3]
        )
        request.node.stash[_BREACH_KEY] = (
            f"pywrkr: every request failed ({result.total_errors}/{result.total_requests}) "
            f"for {shown_url}" + (f": {top}" if top else "")
        )
    if not result.passed:
        # Recorded rather than raised: pytest.fail() inside a fixture is a
        # setup *error*, and a breached SLO is a failing test, not a broken
        # one. pytest_runtest_call below turns this into the failure.
        breaches = "\n".join(
            f"  - {v.expression} (measured {v.metric} = {_format_metric(v)})"
            for v in result.thresholds
            if not v.passed
        )
        request.node.stash[_BREACH_KEY] = (
            f"pywrkr threshold(s) breached for {shown_url}:\n{breaches}"
        )
    return result
