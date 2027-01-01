# Python API and pytest plugin

pywrkr can run inside a Python program, a notebook or a test suite. This page is the reference for
the library API and the pytest plugin.

## Running a benchmark

```python
import pywrkr

result = pywrkr.run("https://api.example.com/health", connections=50, duration=30)

assert result.percentiles.p95 < 0.3
assert result.error_rate < 1.0
print(f"{result.requests_per_sec:,.0f} req/s over {result.duration:.1f}s")
```

Latencies are in seconds. `error_rate` is a percentage.

| Function | Description |
|----------|-------------|
| `pywrkr.run(target, *, on_tick=None, **options)` | Blocking run |
| `await pywrkr.arun(target, *, on_tick=None, **options)` | Async run, for use inside an event loop |

`target` is a URL, or a `pywrkr.Config`. With a URL, `options` are `Config` fields. With a
`Config`, the only option allowed is `thresholds`, which replaces the config's thresholds.

`run()` raises `RuntimeError` inside a running event loop. `arun()` never calls `asyncio.run`, so
several runs can be awaited together:

```python
results = await asyncio.gather(
    pywrkr.arun(url, connections=5, duration=30),
    pywrkr.arun(url, connections=50, duration=30),
)
```

A library run prints no report or progress line, installs no signal handlers and never exits the
process. pywrkr still logs warnings through `logging` (logger names start with `pywrkr`); without
any logging setup Python writes them to stderr.

## Config

`Config` is the class the CLI builds (`BenchmarkConfig`).

| Field | Default | Meaning |
|-------|---------|---------|
| `url` | required | Target URL, `http` or `https` |
| `connections` | `10` | Concurrent connections |
| `duration` | `10.0` | Seconds to run. For URL calls with a request count, the default is `None` |
| `num_requests` | `None` | Request count limit |
| `threads` | `4` | No effect; kept for wrk-style settings |
| `method` | `"GET"` | HTTP method |
| `headers` | `{}` | Request headers |
| `body` | `None` | Request body as `bytes` |
| `timeout_sec` | `30.0` | Request timeout in seconds, greater than 0. `None` is refused: there is no "no timeout" |
| `keepalive` | `True` | Reuse connections |
| `basic_auth` | `None` | `"user:password"` |
| `cookies` | `[]` | `"name=value"` strings |
| `session_cookies` | `True` | Keep a cookie jar per virtual user |
| `http2` | `False` | Use HTTP/2 (needs the `http2` extra) |
| `follow_redirects` | `False` | Follow 3xx responses |
| `verify_content_length` | `False` | Check response lengths |
| `max_response_bytes` | `16777216` | Positive integer. Limit per decoded HTTP body read. Larger responses count as `ResponseTooLargeError` |
| `read_body` | `True` | Read response bodies |
| `random_param` | `False` | Add a random query parameter per request |
| `latency_breakdown` | `False` | Record DNS, connect, TLS and transfer times |
| `users` | `None` | Virtual users. Setting it selects user simulation |
| `ramp_up` | `0.0` | Seconds to start all users |
| `think_time`, `think_time_jitter` | `0.0`, `0.5` | Pause between requests per user |
| `rate`, `rate_ramp` | `None` | Target requests per second, and the ramp end. A ramp needs `rate` and `duration` |
| `fail_on_rate` | `None` | Minimum percentage of `rate`, above 0 and up to 100. Needs `rate` |
| `traffic_profile` | `None` | A traffic profile object. Needs `rate` and `duration`, and excludes `rate_ramp` |
| `scenario` | `None` | A `Scenario`, see [scenarios.md](scenarios.md) |
| `ssl_config` | from environment | `SSLConfig(verify, ca_bundle, allow_insecure_credentials)` |
| `tags` | `{}` | Metadata added to results |
| `otel_endpoint`, `prom_remote_write`, `export_interval` | `None` | Metric export, see [observability.md](observability.md) |
| `thresholds` | `[]` | A list, see [thresholds](ci.md#thresholds). Strings such as `"p95 < 300ms"` work in a `Config` and as a keyword of `run()` |
| `verbosity` | `0` | 0 to 4 |

The remaining fields belong to the CLI's output and baseline handling: `json_output`,
`csv_output`, `html_output`, `html_report`, `live_dashboard`, `baseline`, `save_baseline`,
`fail_on`, `strict_config`, `compare_format`. A library run writes no files and applies no baseline,
whatever these say. Use `compare_results` or `pywrkr compare` for baselines. `allow_partial`,
`rate_nodes` and `websocket` belong to distributed and WebSocket runs, which `run()` does not start.

Notes:

- For URL calls, a non-`None` `num_requests` with `duration` omitted removes the time limit.
  `num_requests=None` keeps the 10-second default. If both a non-`None` request count and a
  duration are supplied, the run stops at whichever limit comes first. A prebuilt `Config` keeps
  its own duration, including the 10-second default. Set `duration=None` on the Config for no
  time limit. When the request cap ends a flat-rate run early, the rate floor uses the measured
  send span, capped at the duration.
- Virtual users run for a duration. Combining `users` with `num_requests` raises `ValueError`
  before the run starts.
- A load option that is out of range, such as `duration=0` or `threads=0`, raises `ValueError`
  before the run, by the same rules as on the command line. So does an option without the one it
  needs, such as `rate_ramp` or `fail_on_rate` without `rate`, `users` with `duration=None`, or
  `export_interval` without an endpoint. `ramp_up` must be shorter than `duration`,
  `export_interval` must be at least 1 second, and a metrics endpoint must be a usable URL.

Scenarios need a `Config` or the `scenario` keyword:

```python
config = pywrkr.Config(
    url="https://api.example.com",
    users=100,
    ramp_up=10,
    think_time=0.5,
    scenario=pywrkr.load_scenario("flow.yaml"),
)
result = pywrkr.run(config)
print(result.steps["checkout"]["p95"])
```

`load_scenario(path)` reads a JSON or YAML file. The run always sends to `Config.url`.

## Thresholds and verdicts

A failed threshold is a verdict on the result, not an exit.

```python
result = pywrkr.run(url, duration=30, thresholds=["p95 < 300ms", "error_rate < 1%"])
for v in result.thresholds:
    print(v.expression, "pass" if v.passed else "FAIL", v.actual)
if result.exit_code:
    raise SystemExit(result.exit_code)
```

A `ThresholdVerdict` has `expression`, `metric`, `actual` (`None` when not measured), `passed` and
the property `measured`.

## Result

`Result` is a frozen dataclass.

| Attribute | Type | Meaning |
|-----------|------|---------|
| `duration` | `float` | Wall-clock seconds |
| `total_requests` | `int` | Requests made |
| `total_errors` | `int` | Failed requests |
| `requests_per_sec` | `float` | Throughput |
| `error_rate` | `float` | Errors as a percentage, `0.0` with no requests |
| `total_bytes` | `int` | Body bytes received |
| `latency` | `Latency` | `min`, `max`, `mean`, `median`, `stdev` |
| `percentiles` | `Percentiles` | See below |
| `status_codes` | `dict[int, int]` | Responses per status |
| `error_types` | `dict[str, int]` | Errors per type |
| `http_versions` | `dict[str, int]` | Responses per protocol version, for example `{"1.1": 3960}` |
| `rps_per_second` | `list[int]` | Completed requests in each second of the run |
| `rps_timeline` | `list[tuple[float, int]]` | Per-connection interval counts, summed per second or more above 100,000 entries. Prefer `rps_per_second` |
| `steps` | `dict[str, dict]` | Per-step statistics of a scenario |
| `thresholds` | `tuple[ThresholdVerdict, ...]` | Threshold verdicts |
| `passed` | `bool` | Every threshold passed. `True` with no thresholds |
| `all_failed` | `bool` | Requests were made and all failed |
| `crashed_workers` | `int` | Connections or users that died of an unexpected exception |
| `export_errors` | `list[dict]` | Failed metric exports (`exporter`, `endpoint`, `error`) |
| `exit_code` | `int` | The code the CLI would use |
| `stats` | `WorkerStats` | Raw statistics. Its latency lists are random samples in a long run; use `latency` and `steps` for min, max and mean |

`Percentiles` has `p50`, `p75`, `p90`, `p95`, `p99`, which read `0.0` when nothing was measured.
It also supports `result.percentiles["p99.9"]`, `"p99.9" in result.percentiles`,
`.get(key, default)` and `.as_dict()`. `p99.9` and `p99.99` exist only with at least 1,000 and
10,000 samples.

Use `exit_code` for the final verdict. `passed` looks at thresholds only, so it is `True` even when
every request failed. `exit_code` is `2` for a failed threshold, else `1` when every request failed,
a worker crashed or the run missed an explicit `fail_on_rate` floor, else `4` when a metric export
failed, else `0`. A rate warning alone leaves the exit code unchanged. The library never returns `3`.

`result.to_dict()` returns a copy of exactly what `--json` writes, and `to_json(indent=2)` gives the
same as text. See [output.md](output.md). The result of a library run can be saved and passed to
`pywrkr compare`:

```python
from pathlib import Path

Path("current.json").write_text(result.to_json())
```

## Live progress

`on_tick` is called about once a second with a `LiveStats`: `elapsed`, `total_requests`,
`total_errors`, `requests_per_sec` (average since the start) and `active_users` (`None` without
`users`). A run shorter than one second calls it zero times. An exception from it is logged and the
run continues.

```python
pywrkr.run(url, duration=60, on_tick=lambda s: print(s.elapsed, s.requests_per_sec))
```

## Errors

All of these are raised before any request is sent.

| Exception | Raised when |
|-----------|-------------|
| `TypeError` | Unknown option, `url` passed as a keyword, extra options with a `Config`, or a target that is not a URL or `Config` |
| `ValueError` | Missing or invalid URL (`ws://` is refused), bad threshold, `basic_auth` without `:`, `verbosity` outside 0 to 4, a method or header that HTTP cannot send, scenario without steps, invalid scenario step path or `think_time`, assertions on a `ws:` step, placeholder that can never be filled |
| `pywrkr.InsecureCredentialsError` (a `ValueError`) | Credentials would go to an `https` target without certificate verification |
| `pywrkr.CABundleError` | The CA bundle cannot be used and the run would open it |
| `RuntimeError` | `run()` called inside a running event loop |

Request failures such as timeouts and HTTP 500 are not exceptions. They are counted in the result.

When you omit `ssl_config` or pass `None`, the library reads `PYWRKR_SSL_VERIFY`, `PYWRKR_CA_BUNDLE`
and `PYWRKR_ALLOW_INSECURE_CREDENTIALS` at the start of each run. To override all three variables,
supply a fresh `SSLConfig()` or edit `config.ssl_config`. For example, `SSLConfig(verify=False)`
keeps verification disabled even when `PYWRKR_SSL_VERIFY=1`.

An untouched default `ssl_config` keeps reading the environment when you reuse it in another
prebuilt `Config`, including the setting that allows credentials over unverified TLS.
Passing that same object directly to `run(url, ssl_config=other_config.ssl_config)` or
`arun(url, ssl_config=other_config.ssl_config)` uses its field values and ignores the environment.
See [TLS verification](cli-reference.md#tls-verification) and
[Credentials](cli-reference.md#credentials).

## Stability

The names in `pywrkr.__all__` are the supported API. Breaking changes to them need a major release.
Everything else is an implementation detail. The package ships `py.typed`, so type checkers see the
annotations. A runnable example is in [`examples/library_usage.py`](../examples/library_usage.py).

## pytest plugin

```bash
pip install "pywrkr[pytest]"
```

The plugin registers itself.

```python
import pytest


@pytest.mark.pywrkr(
    url="/health",
    connections=20,
    duration=10,
    thresholds=["p95 < 200ms", "error_rate < 1%"],
)
def test_health_meets_slo(pywrkr_result):
    assert 200 in pywrkr_result.status_codes


def test_search_budget(pywrkr_bench):
    result = pywrkr_bench("/api/search?q=widget", connections=50, duration=15)
    assert result.percentiles.p95 < 0.5
    assert result.exit_code == 0
```

### Fixtures and marker

| Name | Description |
|------|-------------|
| `pywrkr_bench(url, **options)` | Runs a benchmark and returns a `Result`. Options are those of `run()`. It never fails the test by itself |
| `pywrkr_result` | The `Result` of the test's `pywrkr` marker |
| `@pytest.mark.pywrkr(url, **options)` | Declares the benchmark. `url` may be positional or a keyword |

If a marked test passes without starting a benchmark through one of these fixtures, the benchmark of
its marker runs after the test body. With a mark on a class, or `pytestmark` in a module, this holds
for each test in it. A marker without a URL is only a label, for example for `-m pywrkr`.

A marked test fails when a threshold is breached, when every request failed, when a connection or
virtual user crashed, or when the rate is below `fail_on_rate`. If another plugin runs a test again,
only the last attempt counts. The failure names the metric and the measured value:

```text
E       Failed: pywrkr threshold(s) breached for /health:
E         - p95 < 1ms (measured p95 = 2.85ms)
```

The breach replaces any assertion error from the test body. `pywrkr_result` without the marker is a
usage error.

### Options and settings

| Name | Where | Description |
|------|-------|-------------|
| `--pywrkr-run` | command line | Run the benchmarks |
| `--pywrkr-json DIR` | command line | Write each result to `DIR` as JSON, named after the test's node id plus a short hash of it |
| `pywrkr_base_url` | ini | Prefix for a relative target. A URL with `://` is used as is |
| `pywrkr_duration` | ini | Default duration in seconds. Not used for a benchmark with `num_requests` and no `duration` |
| `pywrkr_connections` | ini | Default connection count |

```ini
[pytest]
pywrkr_base_url = http://localhost:8080
pywrkr_duration = 10
pywrkr_connections = 20
```

A relative target without `pywrkr_base_url` is a usage error.

Without `--pywrkr-run`, every test that has the marker or uses `pywrkr_bench` is skipped, because
benchmarks put real load on the target. Put the flag in your performance job, not in `addopts`.

A test that calls `pywrkr_bench` several times writes one JSON file, holding the last result.

### Terminal summary

```text
============================== pywrkr benchmarks ===============================
Test                    Requests      Req/s        p50        p95        p99   Errors  Verdict
----------------------------------------------------------------------------------------------
test_health_meets_slo      3,890    1,942.9     2.52ms     2.85ms     3.06ms    0.00%  FAIL
                         breached: p95 < 1ms
test_search_budget         3,895    1,946.6     2.52ms     2.86ms     3.09ms    0.00%  PASS
test_down                  3,940    1,968.0     2.50ms     2.76ms     2.99ms  100.00%  FAIL
                         every request failed
```

### pytest-xdist

`--pywrkr-run` with more than one xdist worker (`-n 2`, `-n auto`, `--tx '2*popen'`) is a usage
error. `-n 0` and `-n 1` work. Parallel benchmarks compete for CPU and load the target together, so
their numbers are wrong. Run them separately:

```bash
pytest -n auto -m "not pywrkr"                # fast tests in parallel
pytest -p no:xdist -m pywrkr --pywrkr-run     # benchmarks alone
```

`-m pywrkr` selects marked tests only. Tests that use `pywrkr_bench` without the marker need their
own selection.

### Feeding a baseline

```bash
pytest -p no:xdist -m pywrkr --pywrkr-run --pywrkr-json perf-results/
pywrkr compare baseline.json perf-results/test_perf.py-test_health_meets_slo-*.json \
    --fail-on "p95 > +10%"
```

The `*` stands for the hash, which keeps the files of similar tests apart. It is the same in every
run, so a CI job can also use the full name.

See [`examples/test_perf_example.py`](../examples/test_perf_example.py) and
[`pywrkr compare`](ci.md#pywrkr-compare).
