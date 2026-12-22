# pywrkr

[![CI](https://github.com/kurok/pywrkr/actions/workflows/python-package.yml/badge.svg)](https://github.com/kurok/pywrkr/actions/workflows/python-package.yml)
[![CodeQL](https://github.com/kurok/pywrkr/actions/workflows/codeql.yml/badge.svg)](https://github.com/kurok/pywrkr/actions/workflows/codeql.yml)
[![Latest release](https://img.shields.io/github/v/release/kurok/pywrkr)](https://github.com/kurok/pywrkr/releases/latest)
[![Python versions](https://img.shields.io/pypi/pyversions/pywrkr)](https://pypi.org/project/pywrkr/)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
[![codecov](https://codecov.io/gh/kurok/pywrkr/graph/badge.svg)](https://codecov.io/gh/kurok/pywrkr)

**Load-test any HTTP endpoint in one command — and get wrk/ab-grade numbers without the wrk/ab setup.** `pywrkr` is a pure-Python benchmarking CLI: point it at a URL and get latency percentiles (p50–p99.99; p99.9 from 1,000 samples, p99.99 from 10,000), a throughput timeline, status/error breakdowns, and CI-ready SLO checks.

Five load modes (duration, fixed-count, virtual users, constant rate, traffic profiles), HAR-file import to turn a browser recording into a test, and OpenTelemetry / Prometheus export — no JVM, no YAML, no cluster.

## Demo

![Benchmarking an HTTP endpoint with pywrkr: a live requests/sec counter during the run, then a full report with latency percentiles, a status-code breakdown, and a throughput timeline](https://raw.githubusercontent.com/kurok/pywrkr/main/docs/assets/demo.gif)

<sub>Recorded with [asciinema](https://asciinema.org) + [agg](https://github.com/asciinema/agg) — regenerate with `docs/record-demo.sh`.</sub>

## Install

```bash
pip install pywrkr
```

## Minimal example

```bash
# 10 connections, 5-second benchmark
pywrkr https://example.com -c 10 -d 5
```

That's it. Add `--json results.json`, `--html-report report.html`, `--threshold "p95<300ms"`, or `-u 1000` for virtual users when you need more — see [Quick Start](#quick-start) below.

> **See also:** [awesome-http-benchmark](https://github.com/denji/awesome-http-benchmark) — a curated list of HTTP(S) load & benchmarking tools (wrk, ab, k6, vegeta, …) where pywrkr fits in.

## Features

- **HAR import** (`har-import`): convert browser-recorded HAR files into pywrkr scenarios or URL lists — dramatically cuts test authoring time
- **Scripted scenarios** (`--scenario`): multi-step flows with variable extraction and `${var}` correlation — log in, capture the token, and hit authenticated endpoints with it
- **Library API** (`pywrkr.run` / `pywrkr.arun`): pure Python, so load tests live inside pytest suites, notebooks, and CI scripts — typed `Result`, thresholds as verdicts instead of `exit()`
- **HTTP/2** (`--http2`): protocol-representative load against modern edges, via a pluggable client backend — the negotiated protocol is reported, never assumed
- **Per-user sessions:** each virtual user keeps its own cookie jar, so cookie-session logins work and N users look like N real clients rather than one anonymous loop
- **Data-driven testing** (`--data`): CSV/JSON feeders with `loop`/`sequential`/`random`/`unique` strategies plus built-in generators (`${uuid()}`, `${randint()}`, `${counter()}`, …) — 1000 users with 1000 distinct payloads, not 1000 copies of one request
- **Six benchmarking modes:**
  - **Duration mode** (`-d`): wrk-style, run for N seconds
  - **Request-count mode** (`-n`): ab-style, send exactly N requests
  - **User simulation mode** (`-u`): simulate virtual users with ramp-up and think time
  - **Rate limiting mode** (`--rate`): send requests at a controlled, constant rate (with optional ramp)
  - **Traffic profiles** (`--traffic-profile`): realistic traffic shaping — sine waves, spikes, step functions, business-hour curves, and CSV replay
  - **Autofind mode** (`--autofind`): automatically ramp load to find maximum sustainable capacity
- **Detailed latency statistics:** min/max/mean/median/stdev, percentiles (p50-p99.99; p99.9 needs 1,000 latency samples, p99.99 needs 10,000), histogram, and ab-style "percentage served within" table
- **Throughput timeline:** requests/sec over time in ASCII bar chart
- **Multiple output formats:** terminal, CSV (`-e`), JSON (`--json`), HTML (`-w`)
- **HTTP features:** keep-alive toggle, Basic auth (`-A`), cookies (`-C`), custom headers (`-H`), POST body (`-b`/`-p`), content-length verification (`-l`)
- **Cache-busting** (`-R`): append a unique random query parameter to each request URL
- **Graceful shutdown:** SIGINT/SIGTERM stops the run, prints the report for what it measured, writes `--json`/`--csv`/`--html-report` and exits `130`; the results are marked `interrupted`. In-flight requests get a 2-second grace and are then cancelled, and a second Ctrl-C skips the grace. This holds for `-u`, `--url-file` (the endpoints finished so far plus the partial one are written) and `--autofind` (the ramp is reported as inconclusive). In distributed mode the master tells the workers to stop, reports what they measured and exits `130`; a worker interrupted by its own signal exits `130` and marks the merged run `interrupted` (see [Distributed Mode](#distributed-mode))
- **Live progress display** with requests/sec, error count, and active user count
- **SLO-aware thresholds** (`--threshold`): pass/fail criteria like `p95 < 300ms`, `error_rate < 1%` with non-zero exit code on breach — CI-ready
- **Regression detection** (`pywrkr compare`, `--baseline`): gate a PR on *relative* change — "fail if p95 got 10% worse than main" — with a markdown delta table for the PR comment
- **Native observability export:** OpenTelemetry (`--otel-endpoint`) and Prometheus remote write (`--prom-remote-write`), streamed live during the run with `--export-interval` — windowed percentiles, cumulative counters
- **Test metadata tags** (`--tag`): attach environment, build, region labels to metrics and JSON output

### HAR / Browser-Recording Import

Convert browser-recorded [HAR files](http://www.softwareishard.com/blog/har-12-spec/) (from Chrome DevTools, Firefox, Charles Proxy, Fiddler, etc.) into pywrkr scenarios or URL lists. Similar to k6's HAR converter and JMeter's HTTP(S) Test Script Recorder.

```bash
# Convert HAR to a pywrkr scenario (JSON):
pywrkr har-import recording.har -o scenario.json

# Then run the generated scenario (URLs come from the scenario):
pywrkr --scenario scenario.json -u 100 -d 60

# Or convert to a URL file for --url-file mode:
pywrkr har-import recording.har --format url-file -o urls.txt
pywrkr --url-file urls.txt -c 50 -d 30
```

**Recording a HAR file:**

1. Open Chrome DevTools (F12) → Network tab
2. Navigate through your application
3. Right-click the network log → "Save all as HAR with content"

**Filtering options:**

```bash
# Only include requests to specific domain(s):
pywrkr har-import recording.har --domain api.example.com -o scenario.json

# Include static assets (CSS, JS, images — excluded by default):
pywrkr har-import recording.har --include-static -o scenario.json

# Exclude analytics/tracking URLs:
pywrkr har-import recording.har --exclude '/analytics' --exclude '/tracking' -o scenario.json

# Only include specific URL patterns:
pywrkr har-import recording.har --include '/api/v2' -o scenario.json

# Preserve original request headers (default: only Content-Type):
pywrkr har-import recording.har --preserve-headers -o scenario.json

# ...and keep one the default skip list drops (CSRF/origin checks):
pywrkr har-import recording.har --preserve-headers --keep-header Referer --keep-header Origin -o scenario.json

# Add status code assertions from recorded responses:
pywrkr har-import recording.har --assert-status -o scenario.json

# Adjust think time (inter-request delay derived from recording):
pywrkr har-import recording.har --think-time-multiplier 0.5 -o scenario.json   # 2x faster
pywrkr har-import recording.har --no-think-time -o scenario.json               # no delays
```

**HAR import options:**

| Flag | Description |
|------|-------------|
| `har_file` | Path to the HAR file (positional, required) |
| `-o` / `--output` | Output file path (default: print to stdout) |
| `--format` | Output format: `scenario` (default) or `url-file` |
| `--name` | Scenario name (default: derived from filename) |
| `--include-static` | Include static assets (CSS, JS, images, fonts) |
| `--domain` | Only include requests to this host and its subdomains (repeatable). `host:port` also requires that port; a bare host matches any port |
| `--exclude` | Exclude URLs matching regex pattern (repeatable) |
| `--include` | Only include URLs matching regex pattern (repeatable) |
| `--preserve-headers` | Keep original request headers. Client-managed headers (`Host`, `Connection`, `Content-Length`, `User-Agent`, `Accept-Encoding`, `Referer`, `Origin`, the `Sec-Fetch-*` hints) are still dropped; `Cookie` and `Authorization` are kept |
| `--skip-headers` | Do not copy this header even with `--preserve-headers` (repeatable, case-insensitive). Adds to the default skip list |
| `--keep-header` | Keep this header even though the default skip list or `--skip-headers` drops it, e.g. `Referer` or `Origin` for CSRF/origin checks (repeatable, case-insensitive) |
| `--no-think-time` | Don't derive think times from recorded timing |
| `--think-time-multiplier` | Scale derived think times (default: 1.0) |
| `--assert-status` | Assert recorded 2xx/3xx status codes |

> **Recorded credentials.** A HAR captured from a logged-in session contains
> whatever that session was authenticating with. `--preserve-headers` keeps
> `Cookie` (a session cookie is written to the file in plain text),
> `Authorization`, `X-API-Key` and similar; the query string is copied into the
> step path whether or not that flag is used, so `?access_token=...` ends up in
> the generated file too; and with `--format scenario` a recorded login's
> request body carries its password. These are deliberately not stripped,
> because a scenario is usually replayed against the same environment, but
> `har-import` warns when it writes something that looks like a credential: a
> header, query parameter or request body field whose name looks like one (JSON
> keys at any depth, URL-encoded form fields and multipart part names, including
> short names such as `pwd`, `pass1` and `app_key`), or a request body whose text
> mentions a password, secret, token, API key, credential or bearer token. Field names that
> look like a value rather than a name are shown as `<unnamed field>`, so the
> warning avoids printing token-like values. Headers dropped by the default skip
> list are listed once on stderr as a warning, never their values, so a session
> that lived in a dropped header is visible instead of silent; bring one back
> with `--keep-header NAME`. Repeated `cookie` fields in the HAR are joined
> with `; ` into one `Cookie` header. The check leans towards warning, so expect the occasional false
> alarm. Replace the values with a template such as `${token}` and supply them
> at run time before committing the file.

## Library usage

pywrkr is pure Python, so a load test can live *inside* a pytest suite, a notebook, or an
orchestration script — no subprocess, no JSON parsing:

```python
import pywrkr

result = pywrkr.run("https://api.example.com/health", connections=50, duration=30)

assert result.percentiles.p95 < 0.3
assert result.error_rate < 1.0
print(f"{result.requests_per_sec:,.0f} req/s over {result.duration:.1f}s")
```

Any `Config` field works as a keyword — `headers`, `cookies`, `tags` and `ssl_config` included:

```python
result = pywrkr.run(url, headers={"Authorization": "Bearer …"}, tags={"env": "staging"})
```

`run()` and `arun()` read `PYWRKR_SSL_VERIFY`, `PYWRKR_CA_BUNDLE` and `PYWRKR_ALLOW_INSECURE_CREDENTIALS` when you pass no `ssl_config`, and raise `InsecureCredentialsError` (a `ValueError`) before any request when credentials would go to an `https://` target without verification, unless `SSLConfig(allow_insecure_credentials=True)` is set. The pytest plugin calls `run()` and gets the same check. They also raise `CABundleError` before any request when `ssl_config.ca_bundle` cannot be used and the run would open it (verification on and an `https://` or `wss://` target or step). A scheme that comes from a template, such as `${d.url}`, is not seen, so that step is checked only when it runs.

Nothing is printed, no signal handlers are installed, and a breached threshold comes back as a
**verdict on the result** rather than an `exit()`:

```python
result = pywrkr.run(url, duration=30, thresholds=["p95 < 300ms", "error_rate < 1%"])
for verdict in result.thresholds:
    print(verdict.expression, "->", "pass" if verdict.passed else "FAIL", verdict.actual)
if result.exit_code:
    raise SystemExit(result.exit_code)  # same code the CLI would use
```

**Async-native.** `arun()` never calls `asyncio.run`, so it is safe to await inside an existing
loop; `run()` raises a clear error if called from one.

```python
results = await asyncio.gather(
    pywrkr.arun(url, connections=5, duration=30),
    pywrkr.arun(url, connections=50, duration=30),
)
```

**Full control** via `Config`, which is the same object the CLI builds — anything the CLI can
express, the library can:

```python
config = pywrkr.Config(
    url="https://api.example.com",
    users=100,
    ramp_up=10,
    think_time=0.5,
    scenario=pywrkr.load_scenario("flow.yaml"),
)
result = await pywrkr.arun(config)
print(result.steps["checkout"]["p95"])
```

**Live progress** through `on_tick`, called about once a second (an exception from it is logged,
not fatal):

```python
pywrkr.run(url, duration=60, on_tick=lambda s: print(s.elapsed, s.requests_per_sec))
```

### API reference

| Name | What it is |
|------|-----------|
| `run(target, **opts) -> Result` | Blocking run. Raises `RuntimeError` inside a running loop |
| `arun(target, **opts) -> Result` | Async run, awaitable from an existing loop |
| `Config` | The run configuration (alias of `BenchmarkConfig`) — every CLI option is a field |
| `Result` | Typed results; see below |
| `Latency` / `Percentiles` / `ThresholdVerdict` / `LiveStats` | Result components |
| `load_scenario(path) -> Scenario` | Load a JSON/YAML scenario file |

`target` is a URL string plus keyword options, or a prepared `Config`. `thresholds` accepts
expression strings (`"p95 < 300ms"`) as well as parsed objects.

`Result` exposes `total_requests`, `total_errors`, `error_rate`, `requests_per_sec`, `duration`,
`total_bytes`, `latency`, `percentiles`, `status_codes`, `error_types`, `http_versions`,
`rps_timeline`, `rps_per_second`, `steps`, `thresholds`, `passed`, `all_failed`, `crashed_workers`, `exit_code`, and the raw `stats`.
`passed` covers thresholds only; for the CLI's verdict (which also fails a run where every request failed or a worker crashed) use `exit_code`.

**`result.to_dict()` is exactly what `--json` writes** — same schema, same `schema_version`, same keys (`started_at`, `pywrkr_version`, `successful_requests`, …) — so a
result can be fed straight to `pywrkr compare`, a dashboard, or a golden file. `to_json()`
serializes it identically.

`percentiles` is both attribute- and key-addressed, so tail percentiles that only exist for large
samples stay reachable: `result.percentiles.p95`, `result.percentiles["p99.9"]`.

### Stability

`pywrkr.__all__` is the supported surface and is what the versioning promise covers: breaking
changes to those names require a major release. Everything else is an implementation detail. The
worker internals that were once reachable from the package namespace (`pywrkr.worker`,
`pywrkr.make_url`, …) were removed in 3.0 and now raise `AttributeError`; they live in
`pywrkr.workers` and `pywrkr.backends`.

The package ships a `py.typed` marker, so type checkers see the annotations.

Runnable examples: [`examples/library_usage.py`](examples/library_usage.py).

## Requirements

- Python 3.11+

```bash
pip install pywrkr
```

## Container image

A pre-built image is published on every release and on every push to `main`:

```bash
# GitHub Container Registry
docker pull ghcr.io/kurok/pywrkr:latest

# Docker Hub
docker pull docker.io/ryabikov/pywrkr:latest
```

Both registries carry the same tags — `latest`, the release version (`4.1.0`), the minor line
(`4.1`) and the commit (`sha-…`). Run it like the CLI:

```bash
docker run --rm ghcr.io/kurok/pywrkr:latest https://example.com -c 10 -d 5
```

The working directory is the runtime user's home, `/home/pywrkr`, so a relative report path such as
`--json results.json` is written there. To get the report on the host, mount a directory and work in it:

```bash
docker run --rm -v "$PWD:/w" -w /w ghcr.io/kurok/pywrkr:latest \
    https://example.com -c 10 -d 5 --json results.json
```

The mounted directory has to be writable by uid 10001.

The image carries the `http2`, `otel`, `tui` and `yaml` extras, so `--http2`, `--otel-endpoint`,
`--live` and YAML scenario files work in the container as they do in a `pip install 'pywrkr[all]'`
install. (The `pytest` extra is left out: the image runs the CLI, not a test suite.)

Every Python package in the image is pinned by version and sha256 in `requirements-image.txt` and
installed with `pip --require-hashes --only-binary :all:`, so a rebuild of the same commit installs the
same packages; the published image also carries an SPDX SBOM listing them. After changing a dependency
in `pyproject.toml`, regenerate the file with the command in its header.

The image is published for `linux/amd64` and `linux/arm64`, so it pulls natively on Apple Silicon and
other arm64 hosts. It runs as a non-root user (uid 10001) and has a `HEALTHCHECK`. The image built for a
release carries a SLSA build-provenance attestation on **both** registries: the attestation is stored
as an OCI referrer next to the image and names every tag of both registries, and it pins the
digest-pinned Python base image. The build backend (`setuptools`, `wheel`, `build`) is not recorded
in it; it is pinned by version and sha256 in `requirements-build.txt` and installed with
`pip --require-hashes`, and the wheel is built with `--no-isolation`, so it is not resolved from the index.
A local `docker build .` needs BuildKit (the builder's `RUN --network=none`).

## Quick Start

```bash
# Basic 10-second benchmark with 10 connections
pywrkr http://localhost:8080/

# 30 seconds, 200 concurrent connections
pywrkr -c 200 -d 30 http://localhost:8080/api

# Send exactly 1000 requests with 50 connections (ab-style)
pywrkr -n 1000 -c 50 http://localhost:8080/

# Simulate 1500 users for 5 minutes with 30s ramp-up and 1s think time
pywrkr -u 1500 -d 300 --ramp-up 30 --think-time 1.0 http://localhost:8080/

# Cache-busting mode (bypass HTTP caches with random query param)
pywrkr -R -c 100 -d 10 http://localhost:8080/

# Constant rate: 500 requests/sec for 30 seconds
pywrkr --rate 500 -d 30 http://localhost:8080/

# Rate ramp: linearly increase from 100 to 1000 req/s over 60 seconds
pywrkr --rate 100 --rate-ramp 1000 -d 60 http://localhost:8080/

# Traffic profiles: sine wave oscillating up to 500 req/s
pywrkr --rate 500 -d 120 --traffic-profile sine http://localhost:8080/

# Traffic profiles: periodic spikes at 5x baseline
pywrkr --rate 200 -d 60 --traffic-profile "spike:interval=10,multiplier=5" http://localhost:8080/

# Traffic profiles: replay production traffic from CSV
pywrkr --rate 1000 -d 300 --traffic-profile "csv:traffic.csv" http://localhost:8080/

# Autofind: automatically find max sustainable load
pywrkr --autofind --max-error-rate 1 --max-p95 5.0 http://localhost:8080/

# SLO thresholds: exit code 2 if any threshold breached (CI-friendly)
pywrkr --threshold "p95 < 300ms" --threshold "error_rate < 1%" \
    -c 100 -d 30 http://localhost:8080/

# Export metrics to OpenTelemetry collector
pywrkr --otel-endpoint http://localhost:4318 \
    --tag environment=staging --tag build=v1.2.3 \
    -c 100 -d 30 http://localhost:8080/

# Push metrics to Prometheus Pushgateway
pywrkr --prom-remote-write http://pushgateway:9091 \
    --tag region=us-east-1 --tag service=api \
    -c 100 -d 30 http://localhost:8080/

# POST with auth, cookies, and JSON output
pywrkr -n 500 -c 20 -m POST -b '{"key":"val"}' \
    -H "Content-Type: application/json" \
    -A user:pass -C "session=abc123" \
    --json results.json http://localhost:8080/api
```

## Usage

```
usage: pywrkr [-h] [-c CONNECTIONS] [-d DURATION] [-n NUM_REQUESTS]
              [-t THREADS] [-m METHOD] [-H HEADERS] [-b BODY] [-p POST_FILE]
              [-A user:pass] [-C COOKIES] [--no-session-cookies]
              [--allow-partial] [--follow-redirects] [--http2]
              [-k | --keepalive | --no-keepalive] [-l] [-v VERBOSITY]
              [--timeout TIMEOUT] [--ssl-verify] [--allow-insecure-credentials]
              [--ca-bundle FILE]
              [--no-read-body] [-R] [-e FILE] [-w] [--json FILE]
              [--html-report FILE] [--live] [--latency-breakdown] [--tag TAGS]
              [--otel-endpoint URL] [--prom-remote-write URL]
              [--baseline FILE_OR_GLOB] [--save-baseline FILE]
              [--fail-on EXPR] [--strict-config]
              [--compare-format {table,markdown,json}]
              [--export-interval SECONDS] [--threshold THRESHOLDS] [-u USERS]
              [--ramp-up RAMP_UP] [--think-time THINK_TIME]
              [--think-jitter THINK_JITTER] [--rate RATE]
              [--rate-ramp RATE_RAMP] [--traffic-profile PROFILE]
              [--scenario FILE] [--data NAME=FILE]
              [--data-strategy NAME=STRATEGY] [--autofind]
              [--max-error-rate MAX_ERROR_RATE] [--max-p95 MAX_P95]
              [--step-duration STEP_DURATION] [--start-users START_USERS]
              [--max-users MAX_USERS] [--step-multiplier STEP_MULTIPLIER]
              [--url-file FILE] [--master] [--expect-workers N] [--bind HOST]
              [--port PORT] [--worker HOST:PORT]
              [--worker-wait-timeout SECONDS] [--worker-secret SECRET]
              [--ws-message TEXT] [--ws-message-interval SECONDS]
              [--ws-expect-reply] [--ws-reply-timeout SECONDS]
              [--ws-subprotocol NAME] [--ws-ping-interval SECONDS]
              [--ws-max-message-size BYTES] [--ws-close-timeout SECONDS]
              [--ws-reconnect] [--ws-reconnect-delay SECONDS]
              [url]
```

### Options

| Flag | Long | Description |
|------|------|-------------|
| `url` | | Target URL to benchmark (required) |
| `-c` | `--connections` | Number of concurrent connections (default: 10) |
| `-d` | `--duration` | Test duration in seconds (default: 10) |
| `-n` | `--num-requests` | Total number of requests (ab-style; cannot be combined with `-d`) |
| `-t` | `--threads` | Number of worker groups (default: 4) |
| `-m` | `--method` | HTTP method: GET, POST, PUT, DELETE, etc. (default: GET) |
| `-H` | `--header` | Custom header, e.g. `-H "Content-Type: application/json"` (repeatable). `-H @FILE` (a value that starts with `@` and has no `:`) reads one `Name: Value` per line. Also read from `PYWRKR_HEADERS` (see below) |
| `-b` | `--body` | Request body string |
| `-p` | `--post-file` | File containing POST body data |
| `-A` | `--basic-auth` | Basic HTTP auth as `user:pass` (the password may be empty: `user:`); a value with no `:` is refused. `-A @FILE` (a value that starts with `@` and has no `:`) reads exactly one `user:pass` line; `-A @user:pass` stays a literal user name. Also read from `PYWRKR_BASIC_AUTH` |
| `-C` | `--cookie` | Cookie as `name=value` (repeatable) — always sent, in every mode. `-C @FILE` (a value that starts with `@` and has no `=`) reads one `name=value` per line. Also read from `PYWRKR_COOKIE` (see below) |
| | `--no-session-cookies` | Ignore `Set-Cookie`. By default each virtual user keeps its own cookie jar |
| | `--http2` | Use the HTTP/2 backend (needs `pywrkr[http2]`). `-c` then bounds concurrent streams, not connections |
| | `--data` | Attach a CSV/JSON data set as `NAME=FILE` (repeatable), referenced as `${NAME.column}`. Requires `--scenario` |
| | `--data-strategy` | Row hand-out strategy as `NAME=STRATEGY` (repeatable): `loop`, `sequential`, `random`, `unique` |
| | `--baseline` | Compare against previous `--json` results (file or glob to average) and apply `--fail-on`. With `--url-file`: one file saved by a `--url-file` run, compared per endpoint (see [Multi-URL Mode](#multi-url-mode)) |
| | `--save-baseline` | Write this run's results to a file for later `--baseline` comparison. The file is not written when the run was interrupted or failed (see [Regression Testing in CI](#regression-testing-in-ci)). The same file for two of `--baseline`, `--save-baseline` and `--json` is refused (exit `64`). With `--url-file` the file holds every endpoint |
| | `--fail-on` | Regression rule on the baseline delta (repeatable), e.g. `"p95 > +10%"`. Exit code 3 when one fires |
| | `--strict-config` | Fail instead of warning when the baseline used a different load shape |
| | `--compare-format` | Baseline comparison format: `table` (default), `markdown`, `json` |
| `-k` | `--keepalive` | Enable keep-alive (default: on) |
| | `--no-keepalive` | Disable keep-alive |
| | `--no-read-body` | Release the connection instead of reading the response body (opt-in; changes what latency and `total_bytes` measure — see [Skipping the Response Body](#skipping-the-response-body)) |
| `-l` | `--verify-length` | Verify response Content-Length consistency |
| `-v` | `--verbosity` | 0=quiet (default; 1 is the same), 2=warnings, 3=status code per request, 4=method, URL, status, size, latency per request (stderr) (0-4) |
| | `--timeout` | Request timeout in seconds (default: 30) |
| `-e` | `--csv` | Write CSV percentile table to file. With two or more `--url-file` entries it writes `name-N.ext` per endpoint (see `--html-report`) |
| `-w` | `--html` | Print results as HTML table |
| | `--json` | Write JSON results to file |
| `-R` | `--random-param` | Append unique `_cb=<uuid>` query param per request (cache-buster) |
| | `--rate` | Target requests per second (constant rate mode) |
| | `--rate-ramp` | Linearly ramp rate from `--rate` to this value over the duration |
| | `--fail-on-rate` | Fail the run (exit `1`) when the achieved rate is below this percentage of the target, e.g. `--fail-on-rate 95`. Requires `--rate`. Off by default: a shortfall is always reported, but only fails the run when you ask it to. The target is `--rate`, the `--rate-ramp` midpoint, or the `--traffic-profile` integrated over the run, measured over the `-d` send window (in-flight drain excluded); a threshold breach `2` still outranks it |
| | `--traffic-profile` | Traffic shaping profile: `sine`, `step`, `sawtooth`, `square`, `spike`, `business-hours`, or `csv:file.csv` |
| | `--html-report` | Generate interactive Gatling-style HTML report to file: run details, an SLO Thresholds card (PASS/FAIL per `--threshold`, as in the terminal and `--json`), charts, and with `--latency-breakdown` a per-phase table. With two or more `--url-file` entries it writes `name-N.ext` per endpoint (N = the endpoint's 1-based `index` in `--json`), each with that endpoint's own verdicts; one entry keeps the path as given |
| | `--live` | Live TUI dashboard during benchmark (requires `pywrkr[tui]`) |
| | `--scenario` | Path to JSON/YAML scenario file for scripted multi-step requests (supports `extract` + `${var}` correlation) |
| | `--latency-breakdown` | Show detailed per-phase latency breakdown (DNS, TCP, TLS, TTFB, transfer) |
| | `--follow-redirects` | Follow 3xx responses instead of measuring them (default: off, as in wrk/ab). Custom headers are not sent to another origin |
| | `--threshold` / `--th` | SLO threshold (repeatable), e.g. `--threshold "p95 < 300ms"`. Exit code 2 on breach |
| | `--tag` | Metadata tag as `key=value` (repeatable), e.g. `--tag environment=staging` |
| | `--otel-endpoint` | Export metrics to an OpenTelemetry collector (OTLP/HTTP): its base URL (`/v1/metrics` is added when the URL has no path) or the full metrics endpoint |
| | `--prom-remote-write` | Push metrics to Prometheus Pushgateway endpoint |
| | `--export-interval` | Stream metric snapshots every N seconds instead of only at the end (needs an export endpoint) |
| | `--ssl-verify` / `PYWRKR_SSL_VERIFY` | Enable TLS certificate verification (default: disabled). Required when credentials (`--basic-auth`, `--cookie`, credential headers, URL userinfo) go to an `https://` or `wss://` target, unless `--allow-insecure-credentials` is set |
| | `--ca-bundle PATH` / `PYWRKR_CA_BUNDLE` | Path to a custom CA certificate bundle (PEM format). Implies `--ssl-verify`. Use it when the target uses a private or corporate CA |
| | `--allow-insecure-credentials` / `PYWRKR_ALLOW_INSECURE_CREDENTIALS` | Lab use only: send credentials over `https://`/`wss://` without certificate verification (prints a WARNING). Without it such a run exits 64 |
| | `PYWRKR_DENY_PRIVATE_TARGETS` (environment only) | Refuse to open a target connection to any address that is not public (loopback, RFC 1918, link-local, carrier-grade NAT, multicast, and IPv6 forms that wrap them), checked where each connection is made, so it holds whatever DNS answers at run time, for IP literals and after redirects. `1`, `true` or `yes` turn it on; unset, empty, `0`, `false` or `no` leave it off (the default); any other value is an error (exit 64). Not a flag or config field, so a master cannot change it for a worker. Not supported with `--http2` (the run is refused). The single-region Terraform stack sets it on its tasks |

#### Keeping target credentials out of the process table

A value given to `-A`, `-C` or `-H` is visible to other local users in `ps` while the run lasts. Give it in a file or an environment variable instead:

| Variable | Format | When the flag is also given |
|---|---|---|
| `PYWRKR_BASIC_AUTH` | `user:pass` | `-A` wins |
| `PYWRKR_COOKIE` | a Cookie header value, `a=1; b=2` | any `-C` replaces it |
| `PYWRKR_HEADERS` | one `Name: Value` per line | merged; `-H` wins for the same name, ignoring case |

An empty variable counts as unset. The CLI reads these variables; the library API does not. A `@FILE` is read as UTF-8 (at most 64 KiB), blank lines are skipped and a trailing CR is removed. There is no comment syntax, because `#` is valid in a header name. A path that contains `:` (or `=` for `-C`) cannot be used; use the variable. An error never repeats a value from a file or a variable, and pywrkr warns when a credential file is readable by other users (group or world read).

```bash
umask 077
printf 'svc:%s\n' "$SERVICE_PASSWORD" > auth.txt   # mode 0600
pywrkr -A @auth.txt -d 10 -c 10 https://staging.example.com/
# or
PYWRKR_BASIC_AUTH="svc:$SERVICE_PASSWORD" pywrkr -d 10 -c 10 https://staging.example.com/
```

In `--master` mode the credentials are sent to the workers in the run configuration (see [SECURITY.md](SECURITY.md)).

WebSocket options (`--ws-*`) are listed under [WebSocket Benchmarking](#websocket-benchmarking), distributed options (`--master`, `--worker`, `--allow-partial`, ...) under [Distributed Mode](#distributed-mode), and autofind options under [Auto-Ramping / Step Load](#auto-ramping--step-load-autofind).

### User Simulation Options

| Flag | Long | Description |
|------|------|-------------|
| `-u` | `--users` | Number of virtual users (enables simulation mode) |
| | `--ramp-up` | Seconds to gradually start all users (default: 0) |
| | `--think-time` | Mean pause between requests per user in seconds (default: 1.0) |
| | `--think-jitter` | Think time jitter factor 0-1 (default: 0.5, i.e. +/-50%) |

## Output

### Terminal Output

```
======================================================================
  BENCHMARK RESULTS
======================================================================
  Target:            https://api.example.com/v1/items
  Mode:              300 virtual users, 120.0s
  Duration:          124.15s
  Virtual Users:     300
  Ramp-up:           10.00s
  Think Time:        1.00s (+/-50%)
  Avg Reqs/User:     50.8
  Keep-Alive:        yes
  Total Requests:    15,229
  Total Errors:      1
  HTTP Versions:     1.1: 15,229
  Success Rate:      99.99% (15,228/15,229)
  Requests/sec:      122.66
  Transfer/sec:      119.34MB/s
  Total Transfer:    14.46GB

======================================================================
  LATENCY STATISTICS
======================================================================
    Min:          449.00ms
    Max:            4.85s
    Mean:           961.00ms
    Median:         870.00ms
    Stdev:          520.00ms

  Latency Percentiles:
    p50           870.00ms
    p75             1.10s
    p90             1.56s
    p95             2.98s
    p99             4.85s
```

### Transfer and compressed responses

`Total Transfer`, `Transfer/sec`, `total_bytes` and `transfer_per_sec_bytes` count the **decoded**
body: the HTTP client inflates a `Content-Encoding: gzip`/`br` body before pywrkr counts it, so
against a compressing origin these figures are larger than what crossed the network, by the
compression ratio. They are not network throughput. The `--threshold` and `--fail-on` metrics
`total_bytes` and `transfer_rate` use the same decoded counts.

When a response is compressed the report says so, next to the transfer figures:

```
  Total Transfer:    488.28KB
  Body Encoding:     gzip: 100 (transfer counts the decoded body)
  Wire Body:         3.91KB (100 responses, headers excluded)
```

A `Content-Encoding` value that is not one to four plain coding tokens (such as `gzip` or
`gzip, br`) is counted as `other`, and at most 32 distinct values are kept; further values
are also counted as `other`.

- `Wire Body` / `total_wire_bytes` is the sum of the declared `Content-Length` of the responses
  that have a body: the compressed **body** bytes only, without headers, framing or TLS, so it is
  below the network total. A chunked response declares no length, so `wire_bytes_responses` (also
  printed as `N of M responses`) says how many responses the sum covers, and `not measurable` is
  shown when none declared one.
- `content_encodings` in `--json` is a count per encoding, `{}` when no response was compressed.
  `identity` counts as no encoding. HEAD, 1xx, 204 and 304 responses carry no body and add to
  neither figure.
- In a distributed run the workers send these fields too. A worker that predates them is shown as
  `unknown` (`encoding_unknown_responses` in `--json`), not as uncompressed.
- To measure network bytes, ask the server not to compress: `-H "Accept-Encoding: identity"`.
  The response is then sent as-is, and `Total Transfer` equals the body bytes on the wire.

### JSON Output

Use `--json results.json` to save structured results. A single-run report looks like this:

```json
{
  "schema_version": 1,
  "pywrkr_version": "4.1.0",
  "started_at": "2026-12-13T10:15:02+02:00",
  "duration_sec": 124.15,
  "connections": 300,
  "total_requests": 15229,
  "total_errors": 1,
  "successful_requests": 15228,
  "requests_per_sec": 122.66,
  "successful_requests_per_sec": 122.65,
  "transfer_per_sec_bytes": 125120000.0,
  "total_bytes": 15533200000,
  "latency": {
    "min": 0.449,
    "max": 4.85,
    "mean": 0.961,
    "median": 0.87,
    "stdev": 0.52
  },
  "percentiles": {
    "p50": 0.87,
    "p75": 1.1,
    "p90": 1.56,
    "p95": 2.98,
    "p99": 4.85
  },
  "config": {
    "url": "https://api.example.com/v1/items",
    "url_host": "api.example.com",
    "keep_alive": true,
    "threads": 4,
    "timeout_sec": 30.0
  }
}
```

New in the file: `pywrkr_version` (the tool version that wrote it), `started_at` (run start,
ISO-8601 with UTC offset; omitted when unknown), `successful_requests` (`total_requests` minus
`total_errors`, never below 0) and `successful_requests_per_sec`. `requests_per_sec` still counts
every request, failed ones included, so an all-failed run has `requests_per_sec > 0` and
`successful_requests_per_sec == 0`. `config` also records the target as `url` (credentials and
fragments are removed and query values are redacted, names kept, as in every report: `/echo?ms=<redacted>`;
a name is shown only if it looks like a short identifier, otherwise it and bare parameters show as
`<redacted>`; a secret passed as a parameter name that looks like an ordinary word can still appear, so put secrets in values or headers), `keep_alive`, `threads` and `timeout_sec`. `threads`
is the number of worker groups (`-t`), not OS threads; it is `null` in user-simulation and WebSocket
modes, which ignore it, and `compare` does not compare a `null`. The autofind JSON carries the
single-run header keys `schema_version`, `pywrkr_version`, `started_at`, `tags` (always present
here, `{}` when there are none) and a `config` block (`mode: "autofind"`, `url`, `url_host`,
`connections`, `keep_alive`, `threads` (always `null`), `timeout_sec`, `read_body`, plus
`start_users`, `max_users`, `step_multiplier`, `step_duration`, `max_error_rate`, `max_p95`),
followed by the legacy top-level `max_error_rate`, `max_p95` and `step_duration`,
`max_sustainable_users` and the `steps` list. The example shows the new keys with the
existing ones abridged.

An `--autofind` file holds a load ramp, not the metrics of one run, so `compare` and `--baseline`
(also with `--url-file`) refuse it with exit `64` and say it is an `--autofind` result. To use them,
save a normal run at the user count you chose (`-u N`, without `--autofind`). `summary` renders it:
the ramp, one row per step in run order, and the maximum sustainable user count. It exits `0` when a
count was found and `2` when none was (the run itself exits `2`, or `1` when every request failed).
An interrupted ramp is reported as inconclusive and exits `0`; the run itself exits `130`. A failed
metrics export turns either `0` into `4`, as for a single run. Such a file is recognised whatever pywrkr
version wrote it; a file from 4.0.2 or earlier has no `config` block, so its header shows neither the
host (unless `--target` names it) nor the user range.

A `--url-file` run writes `"mode": "multi_url"` with one entry per endpoint in `endpoints`. Each
entry has the full single-run shape, including the `connections` (or `-u` users) and the `config`
block it ran with. The top level carries the shared `config` (without `url` and `url_host`, which
differ per endpoint) and summed `total_requests` and `total_errors`. `compare`, `summary --baseline`
and `summary --fail-on` take a single-run file and refuse this one (exit `64`); plain `summary`, and
so the GitHub Action, still accepts it: `--threshold` is evaluated against each endpoint and any
endpoint that breaches fails the run, and the report has an `Endpoints` table with one row per
endpoint (the headline rows are the worst endpoint's latency, total errors over total requests, and
total requests over the summed endpoint durations, each labelled as such). A `--url-file` run can
use the file as its own `--baseline`, and `--save-baseline` writes this same document with a
top-level `schema_version`. See [Multi-URL Mode](#multi-url-mode).

`interrupted` is always present: `true` when SIGINT/SIGTERM cut the run short (the numbers are
partial, the exit code is `130`), `false` otherwise, including a run that simply reached its
`-d` deadline. In a `--url-file` file it is also set on each endpoint (true only for the one in
flight), and in an `--autofind` file it is set on the truncated step, with `max_sustainable_users`
`null`. `schema_version` stays 1.

`crashed_workers` is always present, except in an `--autofind` file: the number of connections or virtual users that ended with an unexpected exception. In a `--url-file` file it is on each endpoint, not at the top level. Their remaining load was not sent and `total_errors` does not include them. Any value above 0 makes the run exit `1` or stronger. A distributed master adds up its workers' counts; a worker too old to report one counts as 0.

`export_errors` is always present: `[]` when every configured export succeeded (or none was
configured), otherwise one `{"exporter": "otel"|"prometheus", "endpoint": "...", "error": "...",
"phase": "final"|"streaming"}` entry per failed export, with the endpoint redacted. `final` is the
end-of-run export; `streaming` is one aggregated entry per endpoint for `--export-interval` pushes
(`"N of M streaming pushes failed (last: ...)"`), and one more with `"exporter": "streaming"` when
snapshots were dropped or never delivered. The file is written after the exports run, so it records
their outcome. See [Exit codes](#exit-codes).

**Threshold verdicts.** `thresholds` is written to the `--json` file (not to single-run `--save-baseline` files or metrics exports; a `--url-file` baseline is the `--json` document, so it carries them, and `exit_code`, which comparison ignores) only when `--threshold` is configured: one entry per
threshold with `expression`, `metric`, `operator`, `value` (and `step` for a `step:` threshold), the
measured `actual` and `passed`. Values are in base units (seconds, percent). `actual` is `null` and
`passed` is `false` when the run could not measure the metric, as in the console table. The verdicts
are computed from the same numbers as the exit-code gate. In a `--url-file` file each endpoint carries
its own `thresholds` and its own `exit_code`, and the top level adds `exit_code` (the combined code)
and `thresholds_failed_endpoints`, the 1-based `index` of every endpoint that breached a threshold
(`[]` when none did). A single-run file has no top-level `exit_code`: the baseline gate and the HTML
report run after the JSON is written. `schema_version` stays 1.

**Throughput series.** `rps_per_second` is a list of completed requests per whole second from the
run start: index `i` is second `[i, i+1)`, idle seconds are `0`, and its length is
`ceil` of the configured duration for `-d` (of the actual duration for `-n`, or for a run stopped early), so its sum is `total_requests`. The last slot includes requests still in flight at the deadline, so it can be a little higher than a steady rate. WebSocket runs count each message sent (or each opened connection) the same way. The console and HTML timelines are built from
it. `rps_timeline` is one `[seconds_from_start, requests]` entry per *worker interval*: each
connection or virtual user adds its own entries (`-c 2` gives two per interval), each is stamped at
the start of its interval, and an interval closes at the first completion at least a second later,
so it may cover more than one second. It is kept for compatibility and is not a per-second series;
use `rps_per_second`. Each `--url-file` endpoint entry carries both keys. `schema_version` stays 1.

**Compatibility policy.** New keys are additive; `schema_version` is bumped only when a key is
removed, renamed or changes meaning. Readers must ignore keys they do not know, and files written
before a key existed simply lack it (`pywrkr compare` leaves such fields out of the table rows; a `--fail-on` rule on a missing field fails with exit 3, see the `--fail-on` section).

### Exit codes

| Code | Meaning |
|------|---------|
| `0` | Clean run |
| `1` | The run failed after it started: every request failed, a worker crashed (on any node of a distributed run), a worker lost its master mid-run, an output file became unwritable, a `--ca-bundle` went bad mid-run, distributed workers were missing, a worker gave up, an unwritable `har-import`/`openapi-import` output, a `--baseline` that is missing at the end of the run, a `compare --strict-config` mismatch, a remote OpenAPI spec fetch that was refused, timed out or got a 5xx, or every request in every `--autofind` step failed (connection errors or HTTP 4xx/5xx) |
| `2` | A `--threshold` was breached, or `--autofind` found no sustainable load (the target responded but no step passed) |
| `3` | Baseline regression: a `--fail-on` rule fired or could not be evaluated |
| `4` | The OpenTelemetry/Prometheus export failed on an otherwise clean run: the final export, any `--export-interval` streaming push (even if the closing push succeeded), on single-node and distributed runs alike |
| `64` | Invalid command line (sysexits `EX_USAGE`): a bad flag or value, a bad `--threshold`/`--fail-on` expression, or a file or path the command names that is missing or invalid (a `--baseline` that is malformed (unparseable, wrong schema, or a `step_stats` or `baseline_runs` of the wrong type), `--ca-bundle`, a missing output directory, a `--scenario` file, a HAR or OpenAPI input, `compare`/`summary` inputs, or a `--url-file` result passed to `compare`, `--baseline` or `summary --baseline`/`--fail-on`, or the same file for two of `--baseline`, `--save-baseline` and `--json`). Reported before any request is sent; this is the same for the main command and for `compare`, `summary`, `har-import` and `openapi-import` |
| `130` | Interrupted by SIGINT or SIGTERM, in every mode (single-run, `-u`, `--url-file`, `--autofind`, WebSocket, `--master`, `--worker`). A `--master` also exits `130` when any worker reports that it was interrupted. A `--worker` exits `130` when its run was cut short by its own signal or by the master's stop request. The report and files are still written and carry `"interrupted": true`. SIGTERM gives `130` too, not `143`, so a CI job that kills a run on a timeout sees one code. A run that reaches its `-d` deadline is not interrupted |

When several apply, the precedence is `2` > `3` > `1` > `4` > `0`: a failed metrics export never
hides a verdict about the target, and only decides the exit code when nothing else fired. A code
outside this table (such as `130`) outranks all of them. The `--json` file records the failure in
`export_errors`, and `pywrkr summary` exits `4` with the verdict `export-failed` for such a file.
CI that tests `!= 0` is unaffected; CI that tests `== 1` for "something went wrong" must also accept
`4`.

`64` is a rule about timing: it is reported when the command line, or a file or path it names, is
invalid *before* any request is sent, and it never combines with another code. A failure after the
run has started stays `1`. In CI, `2` therefore means only "the target is too slow", and `64` means
"fix the command". Previously usage errors exited `2` (`compare`, `summary`, the import commands and
bad referenced inputs exited `1`); scripts that check `$?` should treat `64` as a usage error.

## Benchmarking Modes

### Duration Mode (wrk-style)

Runs for a fixed duration with a pool of persistent connections:

```bash
pywrkr -c 100 -d 30 http://localhost:8080/
```

### Request-Count Mode (ab-style)

Sends exactly N requests, then stops:

```bash
pywrkr -n 10000 -c 50 http://localhost:8080/
```

### User Simulation Mode

Simulates realistic user behavior with configurable think time and gradual ramp-up:

```bash
pywrkr -u 500 -d 300 --ramp-up 30 --think-time 1.0 http://localhost:8080/
```

Each virtual user:
1. Sends a request
2. Waits for the response
3. Pauses for think time (with jitter)
4. Repeats until duration expires

The ramp-up period gradually introduces users to avoid a thundering herd at startup.

### Scripted Scenarios

A scenario file (JSON or YAML) describes a multi-step flow that every virtual user replays in a loop:

```bash
pywrkr --scenario examples/scenario-correlation.json -u 100 -d 60
```

Each step takes a `path`, plus optional `method`, `headers`, `body`, `think_time`, `name`,
`assert_status`, and `assert_body_contains`. The target host comes from the positional URL, or
from the scenario's own `base_url` when no URL is given.

**Step paths stay on the target host.** A step `path` is appended to `scheme://host[:port]`, so an
HTTP step's path must be empty or start with `/`, `?` or `#`. A literal path that does not (for
example `@10.0.0.5/x`) is refused when the scenario loads (exit 64). A path built from `${...}`
is checked after substitution: a value that would change the host, such as one an earlier step
extracted from a response or one read from a data file, is counted as a `StepPathError` for that
step, the iteration ends, and the virtual user carries on with its next iteration. The value is
not written to the log or the report. A full URL in a path never worked and is refused too. `ws:`
steps carry an absolute URL and have their own rule, below.

**Templated `ws:` URLs stay on the target host.** When the scheme and host of a `ws:` URL are
written out and end with `/`, `?` or `#` before the first `${...}`, as in
`wss://ws.example.com/feed?auth=${token}`, the URL may name any host, as may a URL with no
placeholder. When a `${...}` can change the host or port (`${next}`, `ws://${data.host}/feed`,
`ws://api.example.com:${port}/`, `ws://api.example.com${path}`), the rendered URL must use `ws` or
`wss`, carry no user info, backslash, whitespace or control character, and name the run's target
host: the host of the URL the run was started with (or `base_url`). Case and a trailing dot are
ignored, and the port is not checked. Anything else is counted as a `StepPathError` in the same
way, and no handshake is sent. A run with no target host (possible only by calling
`run_benchmark` directly) refuses every such URL. There is no per-step opt-out.

#### Step assertions

`assert_status` alone lets a load test pass while the API returns well-formed garbage. Each step
can check what actually makes a response correct:

```yaml
steps:
  - name: get-user
    path: /users/42
    assert_status: 200
    assert_body_contains: "email"
    assert_body_regex: '"id":\s*42'
    assert_json:
      "$.id": 42          # must equal
      "$.email": "*"      # must exist, any value
    assert_header:
      X-Trace: "abc123"                    # exact match
      Content-Type: {regex: "^application/json"}   # or a regex
    assert_max_latency: 500ms
```

| Assertion | Checks |
|-----------|--------|
| `assert_status` | Exact status code |
| `assert_body_contains` | Substring is present in the body |
| `assert_body_regex` | Regex matches somewhere in the first 8,192 characters of the body |
| `assert_json` | JSONPath → expected value, or `"*"` for "must exist" |
| `assert_header` | Header equals a string, or matches `{regex: "..."}` |
| `assert_max_latency` | This request took no longer than `500ms` / `1.5s` / `250us` |

`assert_json` uses the same JSONPath subset as `extract`, so the two never disagree. Numbers
compare numerically (`42` matches `42.0`), but booleans stay distinct from numbers — `true` does
not satisfy an expected `1`.

Exact `assert_header` matches are exact: a server sending `application/json; charset=utf-8` will
*not* match `"application/json"`. Use the regex form for prefixes.

Assertion regexes run against text the server under test chooses, on the event loop, and Python's
`re` has no timeout. So `assert_body_regex` and the `assert_header` regex form search only the first
8,192 characters of that text (the same bound `har-import` puts on URLs), and a match further in does
not count. When the text is longer and the answer could depend on where it was cut, such as a
lookahead that reads to the end like `(?!.*ERROR)` or `(?=[^E]*\Z)`; a backreference,
conditional, atomic group, possessive repeat or lookahead inside a lookbehind; or an end anchor or
word boundary in a match running up to the cut, the assertion fails as *undecided* rather than
passing. A pattern that nests an unbounded repeat inside a repeat, the `(a+)+` shape behind
catastrophic backtracking, logs a warning when the scenario loads. That
check is a heuristic and misses some shapes, such as overlapping alternation like `(a|ab)*` and
adjacent repeats like `\s*\s*$`. The limit bounds linear and quadratic patterns; cubic or
exponential ones can still take a long time within it. For large JSON responses, prefer
`assert_json` or `assert_body_contains`.

A failed assertion counts the request as **one** error however many rules broke, and each broken
rule gets its own key in the error distribution. Those keys name the *rule*, never the observed
value — otherwise a per-request latency or payload id would mint a fresh key every time and
overflow the breakdown. The observed value goes to the log at `-v 2`.
The one exception is the status code in `AssertStatus: expected 200, got 503`, which is
named as [Status codes in error keys](#status-codes-in-error-keys) describes.

Bad regexes, unsupported JSONPaths, and nonsense durations are rejected when the scenario file
loads, naming the step.

#### Status codes in error keys

The target chooses its status codes, so only the registered ones (Python's `http.HTTPStatus`) are
named in the error distribution: `HTTP 404`, `ws_handshake_401`, `WSHandshake 503`,
`AssertStatus: expected 200, got 500`. Every other code is grouped by class, as
`HTTP 1xx (unregistered)` to `HTTP 5xx (unregistered)`, or `HTTP other` outside 100-599 (the same
labels follow `ws_handshake_`, `WSHandshake` and `got`). The status code distribution
(`status_codes` in JSON) still counts each code from 100 to 999 on its own; a status below 100
or above 999 (HTTP/1.1 accepts `000`-`099`, and HTTP/2 any integer) is counted as `other` (key `0`
in JSON).

#### Per-step reporting

Scenario runs report each step separately, because an aggregate p95 blends them: if `login` is
40ms and `checkout` is 2s, the headline number describes neither.

```
  PER-STEP BREAKDOWN
    Step          Count   Errors      Req/s         p50         p95         p99         Max
    get-user         35        0       17.3    509.00us    872.00us    894.00us    894.00us
    checkout         34       34       16.8     52.67ms     53.10ms     53.10ms     53.10ms
```

The same blocks appear under `step_stats` in `--json` (with `count` (attempts, including failed ones), `errors`,
`requests_per_sec`, `error_rate` (percent), `min`/`max`/`mean`/`median`/`stdev` and
`p50`/`p75`/`p90`/`p95`/`p99`, plus `p99.9`/`p99.99` when the step had 1,000/10,000 samples; a step
whose attempts all failed before a response has no latency fields) and as a table in `--html-report`. In
distributed mode they are merged across workers like the global stats.

#### Variable extraction & correlation

Steps are not limited to replaying static requests: an `extract` block pulls values out of a
response, and later steps reference them as `${var}`. This is what makes authenticated and
stateful flows testable — login → capture token → call the API with it.

```yaml
name: Login and read profile
on_extract_failure: abort_iteration   # or: continue
on_template_error: abort_iteration    # or: keep_literal
steps:
  - name: login
    method: POST
    path: /auth/login
    body: '{"user": "demo", "pass": "demo"}'
    extract:
      token:
        json: "$.access_token"                 # JSONPath into the JSON body
      session_id:
        header: "X-Session-Id"                 # response header value
      csrf:
        regex: 'name="csrf" value="([^"]+)"'   # first capture group

  - name: get-profile
    path: /me
    headers:
      Authorization: "Bearer ${token}"
      X-Session: "${session_id}"
    assert_status: 200

  - name: submit-form
    method: POST
    path: /form
    body:
      csrf: "${csrf}"
      user_token: "${token}"
```

**Extraction sources** — a rule names exactly one of:

| Source | Expression | Notes |
|--------|-----------|-------|
| `json` | `$.a.b[0].c` | Dotted JSONPath subset: object keys, array indices (negative allowed), and `["quoted keys"]`. Wildcards, slices, filters, and recursive descent are not supported. `$` selects the whole document. |
| `header` | `X-Session-Id` | Response header, matched case-insensitively. |
| `regex` | `value="([^"]+)"` | Searched against the first 8,192 characters of the response body (up to 16,384 are read to confirm a match); capture group 1 is used. The pattern must have at least one group. |

Non-string JSON values keep their JSON spelling (`true`, not `True`); objects and arrays are
re-serialized compactly, so a whole sub-document can be carried between steps.

A `regex` rule is matched against text the server under test chooses, so it gets the same bound as
the [assertion regexes](#scripted-scenarios): only the first 8,192 characters are searched, and a
nested-repetition pattern such as `(a+)+` logs a warning when the scenario loads. On a longer body
the rule fails as *undecided* rather than extracting a value that could be wrong: when the pattern
uses a lookahead that reads to the end, a backreference, conditional, atomic group, possessive repeat
or lookahead inside a lookbehind (as for assertions), and when the match found in the first 8,192
characters is not also the match found in the first 16,384, which catches a capture cut short at the
window's end or a greedy one such as `src="(.*)"` that backtracked onto an earlier match; confirming
a match reads up to 16,384 characters. That check is bounded: if matching reads past the first
16,384 characters (a greedy repeat or a lookahead that runs that far, even from a match starting near
the 8,192 mark), the value can still differ from the whole-body one. Use a `json` rule for values
deep in a large JSON response.

**Where `${var}` works:** the step `path`, header names and values, and the `body` — including
inside nested JSON object/array bodies. Values are inserted verbatim, so URL-encode anything that
needs it on the server side; a path that begins with a placeholder must render to a value starting
with `/`, `?` or `#`. `${...}` is the entire template language: no expressions, no logic.

**Variable scope:** each virtual user has its own variable set, cleared at the start of every
iteration. Users never see each other's tokens, and every iteration starts from the same known
state.

**Failure handling** — both options are scenario-level:

| Option | Values | Behavior |
|--------|--------|----------|
| `on_extract_failure` | `abort_iteration` (default), `continue` | An `extract` rule that produces no value skips the rest of the iteration, or is ignored and the flow continues. |
| `on_template_error` | `abort_iteration` (default), `keep_literal` | A `${var}` that is not bound aborts the iteration, or is sent to the server literally. |

Failures are visible in three places: the `Extract Failures` / `Template Errors` counters in the
terminal summary, the `extract_failures` / `template_errors` fields in JSON output, and the error
distribution as distinct `ExtractFailure: ...` / `TemplateError: ...` keys naming the variable and
the reason. Bad regexes, unsupported JSONPaths, and invalid option values are rejected when the
scenario file loads — not mid-run.

A header rendered from an extracted value is checked for CR, LF and NUL before the request is
built. The server controls what goes into that variable, so a stray newline in a response body
would otherwise reach the HTTP client as a header-injection attempt: the iteration aborts with a
`HeaderInjection: <header>` key in the error distribution, and the virtual user carries on. The
key shows the header name as written in the scenario (`HeaderInjection: ${h}`), never the rendered
name, so response text cannot create new keys. `-H`
values are checked the same way, at parse time.

Those dedicated counters record every occurrence, but the headline `Total Errors` (and therefore
`error_rate` thresholds) charges an iteration at most once: a 401, the extraction that failed on
its body, and the `${var}` that could not resolve as a result are one broken flow, not three.

Working example: [`examples/scenario-correlation.json`](examples/scenario-correlation.json).

### HTTP/2

Most production edges (CDNs, ALBs, nginx, Envoy) serve HTTP/2, and their behaviour under load is
qualitatively different: h2 multiplexes streams over one connection instead of holding a
connection per in-flight request. `--http2` generates protocol-representative load against them.

```bash
pip install 'pywrkr[http2]'
pywrkr --http2 -c 100 -d 30 https://edge.example.com/
```

**`-c` means concurrent streams, not connections.** Under HTTP/1.1, `-c 100` opens 100 sockets.
Under HTTP/2 the client multiplexes, so `-c 100` bounds in-flight streams and the socket count is
far lower — worth remembering when comparing an h1 baseline against an h2 run.

**Protocol negotiation is reported, never assumed.** Over `https://`, ALPN decides; a server that
only offers HTTP/1.1 is used as such, counted separately, and warned about, so a run can't quietly
claim to be an HTTP/2 test:

```
  NEGOTIATED PROTOCOL
    HTTP/2:        9,321 (100.0%)
```

JSON output carries the same counts in `http_versions`. Over `http://` there is no ALPN handshake,
so HTTP/2 is used with prior knowledge (h2c) — the only way `--http2` can mean anything against a
cleartext target. A cleartext server that does not speak h2c will fail the requests rather than
silently downgrade.

**One pool for the whole run.** Every virtual user gets its own client — so cookies stay per-user —
but they all share a single transport, and therefore a single set of h2 connections. `-c` bounds
that shared pool, which is what lets `-u 200 --http2 -c 10` multiplex 200 users over 10 connections
instead of opening one pool per user.

**`--latency-breakdown` reports less on this backend.** The HTTP/2 client has no hooks for the DNS,
TCP and TLS phases, so those are **omitted** rather than reported as zero — a zero would read as an
impossibly fast connection phase. TTFB, transfer and total are still measured. Connection-reuse
counts are omitted for the same reason: under h2, "200 new connections" would be one connection
carrying 200 streams. Which phases a sample measured travels with it over the distributed wire, so
a cluster of `--http2` workers omits them too rather than averaging their zeros into the master's
report.

Everything else — virtual users, rate limiting, traffic profiles, scenarios with correlation and
feeders, thresholds, and baseline comparison — works identically on both backends. Distributed
workers must each have the extra installed; a worker without it refuses the run and says so rather
than contributing HTTP/1.1 load to an HTTP/2 result.

### Regression Testing in CI

Absolute gates (`--threshold "p95 < 300ms"`) rot: loose enough never to fire, or tight enough to
flake on infrastructure noise. What a PR gate usually wants is relative — *"fail if p95 got more
than 10% worse than the last known-good run"*:

```bash
# Record a baseline on main
pywrkr --save-baseline baseline.json -c 100 -d 30 https://api.example.com/

# Gate a PR against it, in one command
pywrkr --baseline baseline.json \
       --fail-on "p95 > +10%" --fail-on "rps < -5%" \
       -c 100 -d 30 https://api.example.com/
```

**When the save is skipped.** An existing baseline file is never replaced by a run that did not
complete. `--save-baseline` writes nothing, and prints `Baseline not saved to FILE: <reason>` on
stderr, when the run was interrupted (`the run was interrupted`), every request failed
(`every request failed`; for a WebSocket run, no socket opened, so a run where some handshakes
failed and others succeeded is saved), a
connection or virtual user crashed (`a worker crashed`, even when a breached threshold makes the
exit code `2`), an output file such as `--json` could not be written
(`an output file could not be written`), or a distributed master got fewer results than workers
and `--allow-partial` is not set (`only N of M workers returned results`). The exit code does not
change. A run that ends `2`, `3` or `4` (threshold breach, regression, failed export) is saved,
because its numbers are complete. A file that did not exist is not created.

**One file for two of these flags is refused.** The baseline is read before anything is written
(including the `--json`, `--csv` and `--html-report` files), and `--baseline`, `--save-baseline`
and `--json` must name three different files (`/dev/null` and other devices may repeat). The same file (also through `./`, a symlink or a
hard link) for any two exits `64` before any request is sent: the run would replace the baseline
it is compared with, so the next run would pass, or `--json` would overwrite a baseline that
`--save-baseline` decided to keep. To keep one file up to date, save to a new file and move it
into place only when the run passes (create `baseline.json` once with a plain
`--save-baseline baseline.json` run). Delete `new.json` first: a skipped save leaves an old file
in place, and `&&` alone would promote it.

```bash
rm -f new.json
pywrkr --baseline baseline.json --fail-on "p95 > +10%" --save-baseline new.json \
       -c 100 -d 30 https://api.example.com/ && mv new.json baseline.json
```

A `--baseline` glob is read before the save and before `--json` is written, so the current run is
never part of its own average (a glob that matches the save or `--json` path averages that file's
earlier content). A rolling job whose glob
matches nothing on its first run exits `1` with `Baseline pattern matched no files`, and still saves,
so the next run has something to compare with.

Or compare two existing `--json` files after the fact:

```bash
pywrkr compare baseline.json current.json --fail-on "p95 > +10%"
```

**`--fail-on` expressions** state the condition under which the gate *fails*, and always compare
the **delta**, never the raw value:

| Expression | Fails when |
|------------|-----------|
| `p95 > +10%` | p95 is more than 10% higher than the baseline |
| `rps < -5%` | throughput dropped by more than 5% |
| `p99 > +50ms` | p99 grew by more than 50ms in absolute terms |
| `error_rate > +0.5` | the error rate rose by more than 0.5 **percentage points** |
| `step:checkout.mean > +20ms` | that scenario step's mean latency grew by more than 20ms |

Metrics: `rps`, `error_rate`, `total_requests`, `total_errors`, `total_bytes`, `transfer_rate`,
`duration`, `min_latency`, `max_latency`, `avg_latency`, `median_latency`, `stdev_latency`, any
percentile (`p50`…`p99.99`; p99.9 and p99.99 exist only for runs with at least 1,000 and 10,000 latency
samples), and `step:<name>.<field>`. A `%` suffix makes a rule relative;
anything else is an absolute delta in the metric's own unit (`ms`/`us`/`s` accepted for latency).

Note the asymmetry for `error_rate`: `+0.5` is half a percentage point, while `+10%` is 10%
*relative* to the baseline error rate.

**Exit codes:** `0` no regression · `2` an absolute `--threshold` was breached · `3` a `--fail-on`
rule fired or could not be evaluated · `64` usage or schema error (a bad flag, a missing or invalid file). When both a threshold and a regression fire, `2` wins. The
full table, including `4` for a failed metrics export, is under [Exit codes](#exit-codes).

**A threshold on a metric the run did not produce fails.** If nothing was measured there is no p95,
and a gate that goes green because it found nothing to check is worse than no gate — the table
prints `not measured` and the run exits `2`. A genuine zero is still a zero: a run with requests and
no errors passes `error_rate < 1%`.

**A `--fail-on` rule that cannot be evaluated fails too.** If the baseline or the current run has
no such metric (a `step:checkout.mean` rule against runs without a `checkout` step, a percentile
that was not recorded), the rule is shown as `[UNKNOWN]`, the summary says how many rules could not
be evaluated, and the exit code is `3`. `OK: all N rule(s) passed` is printed only when every rule
was checked and passed. The JSON output marks each rule `"status": "pass"`, `"fail"` or `"unknown"`
(unknown rules also have `"regressed": true`). A relative rule against a baseline of 0 is still
evaluated: 0 to 0 is `+0.00%` and passes, and 0 to any other value is an infinite change (`+inf%` or
`-inf%`) that fires only when it goes in the rule's direction.
A value that is not a finite number (`NaN`, `Infinity`) counts as missing.

**Output formats:** `--format markdown` produces a table ready to paste into a PR comment;
`--format json` gives a machine-readable verdict. (On the main command the flag is
`--compare-format`.)

**Per-step thresholds.** For a scenario, the aggregate `p95` is a blend of every step — so a
checkout flow whose login is 1ms and whose payment call is 250ms sits comfortably under an aggregate
budget while the step that matters is five times over it, and *adding fast steps improves the
number*. Scope a threshold to one step instead:

```bash
pywrkr --scenario checkout.json -u 50 -d 60 \
       --threshold "step:login p95 < 200ms" \
       --threshold "step:payment p99 < 3s" \
       --threshold "step:payment error_rate < 0.5%" \
       --threshold "p95 < 1s"                        # the aggregate still works
```

```
  Expression                    Actual   Status
  step:login p95 < 50ms         1.07ms     PASS
  step:payment p95 < 50ms     253.91ms     FAIL
  p95 < 500ms                 253.91ms     PASS   <-- the blend hides it
```

Every metric the aggregate form accepts works per step. The step name runs from `step:` to the
metric, so a name containing spaces or colons — which the default `Step N: METHOD /path` naming produces —
needs no quoting.

Two failures are caught **before any load is applied**, because they need different fixes: a
`step:` threshold with no `--scenario` has no steps to measure, and a step name the scenario does not
define is a typo (the error lists the names it does define). A step that exists but never ran —
because an earlier step aborted the iteration — reports `not measured` and fails, like any other
unmeasurable metric.

Note the spelling difference from `--fail-on`, which is one token and so uses a dot:
`--fail-on "step:checkout.mean > +20ms"` against a baseline, `--threshold "step:checkout p95 < 800ms"`
for an absolute gate.

**Comparability.** Results carry a `schema_version` and a snapshot of the load shape (mode,
connections, users, duration, host, keep-alive, threads, timeout). Comparing a 10-user run against a 1000-user baseline is
arithmetically fine and completely meaningless, so `compare` warns when they differ — and fails
with `--strict-config`.

**Riding out noise.** A single baseline run makes every later run look like a regression when the
baseline happened to be lucky. Point `--baseline` at a glob to average several:

```bash
pywrkr compare 'baselines/*.json' current.json --fail-on "p95 > +10%"
```

A recommended recipe: run 3–5 repetitions, discard the first as warm-up, and keep the rest as the
baseline set.

The baseline holds every step and metric that any of the files recorded. Each value is a per-run
mean, percentiles included: the baseline p95 is the mean of the runs' p95 values, not a p95 pooled
over all their requests. A step's `error_rate` is the exception and is pooled (total errors divided
by total attempts), so a short run does not weigh as much as a long one. A key that only some of
the files have (for example `p99.9`, recorded only by runs with enough samples) is averaged over
the files that have it. A step that only some of the runs have is averaged over those runs:
`step_stats.<step>.baseline_runs` records how many, and the output notes it (a `--fail-on` rule on
such a step says "baseline from 2 of 3 runs"). The files' configs are also compared with each other. A field on which they disagree is
reported once, with each file's value and the current run's, and fails with `--strict-config`. A
field they agree on, or that only some of them recorded, is compared with the current run as for a
single file. A `--url-file` result in the glob is an error.
If one of the files holds `NaN` or `Infinity` for a metric, that metric is not measured in the average.

#### GitHub Action

```yaml
- uses: kurok/pywrkr@v4.1.0
  with:
    url: http://localhost:8080/
    args: -c 50 -d 30
    thresholds: |
      p95 < 500ms
      error_rate < 1%
    comment-pr: true
```

That runs the benchmark, gates the job on the thresholds, writes the table to the job summary, and
posts it on the PR — **editing its own previous comment instead of adding a new one**, so a branch
with twenty pushes has one report, not twenty.

Gate on a baseline instead of, or alongside, absolute thresholds:

```yaml
- uses: kurok/pywrkr@v4.1.0
  with:
    url: http://localhost:8080/
    args: -c 50 -d 30
    baseline: perf/baseline.json
    fail-on: |
      p95 > +10%
      rps < -5%
    save-baseline: perf/candidate.json
```

| Input | Default | Description |
|-------|---------|-------------|
| `url` | — | Target URL; must start with `http://`, `https://`, `ws://` or `wss://` (anything else fails the step before pywrkr runs). Omit only if `args` supplies its own target. Pass flags in `args`, never here. |
| `args` | `""` | Any other pywrkr flags, e.g. `-c 50 -d 30 --rate 200`. |
| `thresholds` | `""` | Absolute gates, one per line (`p95 < 500ms`). |
| `baseline` | `""` | Results file or glob to compare against. It must not name or match the `save-baseline` or `results-file` path: the Action reads it after the run, so the run would be compared with itself. The step fails before any request when it does. |
| `fail-on` | `""` | Regression rules, one per line (`p95 > +10%`). Requires `baseline`. |
| `save-baseline` | `""` | Also write this run's results here, to commit or cache. Not written when the run was interrupted or failed; a file left from an earlier run is then untouched, so delete it first if a later step commits or caches it. It must not be the same file as `results-file` (exit `64`). With `--url-file` in `args` it holds every endpoint. `--baseline` and `--fail-on` put in `args` with `--url-file` gate each endpoint and can fail the step, but the `verdict` output stays `pass` (the `baseline` input still goes through `summary`, which refuses a `--url-file` result). |
| `version` | `latest` | Version to install, or `local` for the checked-out tree. |
| `comment-pr` | `false` | Post/update the report on the PR. Needs `pull-requests: write`. |
| `comment-author` | `""` | Login whose PR comment is updated in place; other users' comments are never edited. Empty means the token owner, or `github-actions[bot]` for the workflow's `GITHUB_TOKEN`. A GitHub App token needs `<app-slug>[bot]` here, otherwise each run posts a new comment. |
| `soft-fail` | `false` | Report a breach without failing the step. Applies to a `summary` that rejects its inputs (exit `64`) too: the job stays green; the log has the exact error and the job summary the general reason. |
| `html-report` | `""` | Also write a standalone HTML report here. With two or more `--url-file` entries in `args` it writes `name-N.ext` per endpoint (`r-1.html`, `r-2.html` for `r.html`), not `name.ext`. |
| `results-file` | `pywrkr-results.json` | Where the JSON results go. |
| `summary-file` | `pywrkr-report.md` | Where the rendered markdown goes. |
| `job-summary` | `true` | Append the report to the job summary. |
| `title` | `pywrkr performance report` | Heading used in the report. |

The GitHub API requests behind `comment-pr` do not follow redirects, so `github-token` is never sent
to another host. A redirect is logged as an error, no comment is posted, and the step does not fail.

Outputs: `passed`, `verdict` (`pass` / `threshold` / `regression` / `export-failed` / `usage-error` / `error`), `p50`, `p95`, `p99`,
`rps`, `error-rate`, `total-requests`, `max-sustainable-users`, `results-file`, `summary-file`, `summary-exit-code` (the exit code of `pywrkr summary`). Latencies are in seconds and
`error-rate` is a percentage; a metric the run did not produce comes back as an empty string, so a
downstream step can tell "no data" from "zero".

For a `--url-file` run (several endpoints, one after another) the outputs are one number for the
whole run: `p50`, `p95` and `p99` are each the highest value among the endpoints (not an average;
p50 and p99 may come from different endpoints than p95), `rps` is total requests divided by the
summed endpoint durations, `error-rate` is total errors divided by total requests, and
`total-requests` is the sum. `passed` is `false` when any endpoint breaches a threshold.

For an `--autofind` run `max-sustainable-users` is the user count found (empty when none was, or the
ramp was interrupted), the latencies, `rps` and `error-rate` are those of the step at that count,
`total-requests` is the sum over the steps, and `passed` is `true` only when a count was found. The
`thresholds` and `baseline` inputs do not apply to a ramp and fail the step (verdict `usage-error`);
use `--max-p95` and `--max-error-rate` in `args`.

```yaml
- uses: kurok/pywrkr@v4.1.0
  id: perf
  with: { url: http://localhost:8080/, args: -c 50 -d 30, soft-fail: "true" }
- run: echo "p95 was ${{ steps.perf.outputs.p95 }}s at ${{ steps.perf.outputs.rps }} req/s"
```

Two behaviours worth knowing about:

- **A threshold on a metric the run never produced fails.** If the target was unreachable there is
  no p95, and a gate that goes green because it found nothing to check is worse than no gate.
- **The action depends on no other action.** It installs pywrkr into a private venv using the
  runner's own Python; there is no `uses:` inside it, so adopting it does not pull anything else
  into your supply chain. Every input reaches the shell through the environment rather than being
  interpolated into a script, so an input cannot inject shell commands. The `url` input must be an
  `http(s)` or `ws(s)` URL and is passed to pywrkr last, behind `--`, so it can never be read as an
  option (such as `--url-file=PATH`) or a subcommand; pass flags in `args`, which is split with
  `shlex` and is meant for the workflow author, not for text from outsiders. While pywrkr runs, the
  action turns off GitHub workflow commands (`::stop-commands::` with a fresh token), so text from
  the target, such as a `Content-Encoding` header, cannot forge annotations in your log. This
  protection belongs to the action: pywrkr run directly in a `run:` step does not get it, so keep
  its output out of the job log of untrusted targets or wrap it in the same stop and resume pair.

If you would rather wire it up by hand, `pywrkr summary` is the same code the action calls:

```bash
pywrkr -c 50 -d 30 --json results.json http://localhost:8080/
pywrkr summary results.json \
       --threshold "p95 < 500ms" \
       --baseline perf/baseline.json --fail-on "p95 > +10%" \
       --title "Checkout API" --target "staging" \
       --output report.md --github-output "$GITHUB_OUTPUT"
```

| Option | Description |
|--------|-------------|
| `--threshold` | Threshold to re-check against the results; repeatable |
| `--baseline` | Baseline file or glob to compare against |
| `--fail-on` | Regression rule against the baseline delta; repeatable |
| `--title` | Heading for the report (default: `pywrkr performance report`) |
| `--target` | Target label shown under the heading |
| `--marker` | Prepend the hidden marker the GitHub Action uses to edit its own comment instead of posting a new one |
| `-o`, `--output` | Write the markdown here instead of stdout |
| `--github-output` | Append `key=value` action outputs to this file (usually `$GITHUB_OUTPUT`) |

It re-reads the results file rather than re-running anything, and exits `0` / `2` / `3` on the same
rules as the main command. For an `--autofind` result file it exits `0`
when a sustainable user count was found (or the ramp was interrupted) and `2` when none was; a
failed metrics export turns that `0` into `4`. It refuses `--threshold`, `--baseline` and
`--fail-on` with exit `64`: the file has no metrics of one run.

### WebSocket Benchmarking

Real-time features — chat, live dashboards, trading feeds, collaborative editing — ride on
WebSockets, and what matters about their load is invisible to a request/response benchmarker: a
connection storm, how many sockets a server holds open, how long a message takes to come back on a
socket that is already established. A `ws://` or `wss://` URL switches modes automatically:

```bash
# 500 sockets, each sending a message every second for 60s, measuring round-trip latency
pywrkr wss://ws.example.com/feed -c 500 -d 60 \
       --ws-message '{"op":"ping"}' --ws-message-interval 1 --ws-expect-reply

# Connection storm: open 1000 sockets over 30s and hold them, counting server pushes
pywrkr wss://ws.example.com/feed -c 1000 -d 300 --ramp-up 30
```

`-c` is concurrent sockets, `-d` is how long to hold them, and `--ramp-up` staggers the handshakes
so a connection storm has the shape you asked for instead of arriving all at once.

| Option | Default | Description |
|--------|---------|-------------|
| `--ws-message TEXT` | — | Payload to send; repeat to cycle several. Without any, the run connects and listens |
| `--ws-message-interval S` | `1.0` | Seconds between sends on one socket; `0` sends as fast as the socket allows |
| `--ws-expect-reply` | off | Wait for a reply to each message and report round-trip latency |
| `--ws-reply-timeout S` | `--timeout` | How long to wait for that reply |
| `--ws-subprotocol NAME` | — | `Sec-WebSocket-Protocol` to offer; repeatable |
| `--ws-ping-interval S` | off | Send a ping every S seconds to keep idle sockets alive |
| `--ws-max-message-size B` | 4 MiB | Reject frames larger than this |
| `--ws-close-timeout S` | `5.0` | How long to wait for the peer's close frame |
| `--ws-reconnect` | off | Reopen a socket the server closed instead of leaving the slot empty |
| `--ws-reconnect-delay S` | `1.0` | Pause before reconnecting |

**Which number is the latency?** Stated explicitly rather than left to be inferred, both in the
terminal output and as `websocket.latency_metric` in `--json`:

- With `--ws-expect-reply`, the run's latency — and therefore `--threshold "p95 < 100ms"` — is the
  **message round-trip time**.
- Without it, there is no reply to time, so the latency is the **handshake**.

Handshake and round-trip latency are *also* always reported separately, because a service that
connects instantly and answers slowly and one that does the reverse are different problems that a
single latency line cannot tell apart.

Likewise, `requests_per_sec` counts messages when there are messages to send and connections
otherwise; `websocket.primary_metric` says which.

**What is reported.** On top of the usual percentile/threshold/JSON/HTML machinery, `--json` gains
a `websocket` block:

```json
{
  "websocket": {
    "latency_metric": "rtt",
    "primary_metric": "messages",
    "connections": {"opened": 500, "failed": 0, "dropped": 3, "reconnects": 0,
                    "peak_concurrent": 500},
    "messages": {"sent": 29847, "received": 29844, "sent_per_sec": 497.45,
                 "received_per_sec": 497.40, "bytes_sent": 447705,
                 "bytes_received": 1790640, "reply_timeouts": 3,
                 "unexpected_replies": 0},
    "handshake": {"count": 500, "min": 0.0012, "max": 0.041, "mean": 0.0089,
                  "percentiles": {"p50": 0.0081, "p95": 0.0223, "p99": 0.0388}},
    "rtt":       {"count": 29844, "min": 0.0004, "max": 0.112, "mean": 0.0021,
                  "percentiles": {"p50": 0.0018, "p95": 0.0044, "p99": 0.0091}},
    "close": {"frames_sent": 500, "unacknowledged": 0, "codes": {"1000": 500}}
  }
}
```

`close.unacknowledged` counts sockets whose close frame the server never answered — a server that
does not read its sockets shows up here instead of as a silent zero.

`reply_timeouts` counts messages whose reply missed `--ws-reply-timeout`. After one of those the
socket is out of step — the next frame to arrive belongs to the message that timed out, not to the
one just sent — so pywrkr stops timing until it has drained the backlog, and counts what it drains
as `unexpected_replies`. Those replies are real, they just cannot be attributed to a message, so
they are counted rather than timed. Without that, a single slow response left every later RTT
measured against the previous reply and dragged p50/p95 toward zero for the rest of the connection.

**Clean shutdown.** Every socket is closed with a close frame, on normal completion and on
`Ctrl-C` alike, so a benchmark does not leave the server holding thousands of half-open connections
that poison whatever you measure next. That teardown is deliberately excluded from the reported
duration: waiting on an unresponsive peer is not load, and counting it would deflate every rate
derived from it.

`wss://` uses the same TLS settings as `https://` — `--ssl-verify`, `--ca-bundle` and the
credentials rule below behave identically. That holds for a `wss:` step inside a scenario too: the step's own scheme decides, so
a `wss://` step under an `http://` base URL still gets those options rather than the base URL's.

#### Mixed HTTP + WebSocket scenarios

A `ws:` step in a scenario opens a socket on the *same session* as the HTTP steps around it, so it
inherits their cookies, and `${var}` correlation works across the protocol boundary:

```json
{
  "steps": [
    {"name": "login", "path": "/api/login", "method": "POST",
     "extract": {"token": {"json": "$.token"}}},
    {"name": "subscribe", "ws": "wss://ws.example.com/feed?auth=${token}",
     "send": "{\"op\":\"subscribe\",\"channel\":\"orders\"}",
     "expect_message_contains": "\"subscribed\"",
     "hold": "30s",
     "extract": {"sid": {"json": "$.sid"}}}
  ]
}
```

| Key | Description |
|-----|-------------|
| `ws` | The `ws://`/`wss://` URL. Absolute — `base_url` is not prepended. Templated; a placeholder that can change the host [keeps the URL on the target host](#scripted-scenarios). |
| `send` | Payload to send once the socket is open. Templated. |
| `expect_message_contains` | Wait for a message containing this substring. Scans every arriving message, not just the first, so a confirmation behind a welcome frame or a heartbeat still matches. Its text is what the step's `extract` rules run against. |
| `hold` | Keep the socket open afterwards (`"30s"`, `"250ms"`, or a bare number of seconds), counting what the server pushes. |

The step's latency is the whole thing — handshake, send, and the wait for the expected message —
because that is what a user of a "subscribe and get the first update" flow actually waits for.
`hold` afterwards is passive listening and is not counted in it. HTTP-only keys (`method`, `body`,
`assert_status`) are rejected on a `ws:` step rather than silently ignored.

See [`examples/scenario-websocket.json`](examples/scenario-websocket.json).

**Not supported yet:** distributed WebSocket mode (`--master` rejects a `ws://` target; a mixed
HTTP/WebSocket *scenario* does run distributed), Socket.IO/SockJS protocol layers, and gRPC/SSE.

### pytest Integration

Performance testing usually lives in its own silo, runs rarely, and rots. Being pure Python is
pywrkr's structural advantage over wrk/k6/Gatling, and this is what cashes it in: an SLO becomes a
test in the suite that already exists, failing a PR the way a unit test does.

```bash
pip install "pywrkr[pytest]"
```

The plugin registers itself; there is nothing to enable.

```python
import pytest


@pytest.mark.pywrkr(
    url="/health", connections=20, duration=10, thresholds=["p95 < 200ms", "error_rate < 1%"]
)
def test_health_meets_slo(pywrkr_result):
    assert 200 in pywrkr_result.status_codes


def test_search_stays_under_budget(pywrkr_bench):
    result = pywrkr_bench("/api/search?q=widget", connections=50, duration=15)
    assert result.percentiles.p95 < 0.5
    assert result.requests_per_sec > 100
```

A breached threshold **fails the test**, naming the metric, the bound and what was measured:

```
E   Failed: pywrkr threshold(s) breached for /health:
E     - p95 < 200ms (measured p95 = 412.30ms)
```

`pywrkr_bench` never fails the test itself; assert `result.exit_code == 0` or `not result.all_failed`.
A `@pytest.mark.pywrkr` test fails on a breached threshold and on a run where every request failed. The
summary table shows `FAIL` (with an `every request failed` line) for either.

**Benchmarks skip by default.** They put real load on whatever the base URL points at, and a test
suite is run casually and often. Pass `--pywrkr-run` to execute them; without it they skip with a
reason saying so. Put the flag in your performance CI job, not in `addopts`.

| Option / setting | Where | Description |
|------------------|-------|-------------|
| `--pywrkr-run` | CLI | Actually run the benchmarks. Required. |
| `--pywrkr-json DIR` | CLI | Write each benchmark's JSON result into `DIR`, named after the test's node id. Feeds `pywrkr compare`. |
| `pywrkr_base_url` | ini | Prepended to a relative target, so tests name paths and the host stays an environment detail. An absolute URL in a test always wins. |
| `pywrkr_duration` | ini | Default duration in seconds. |
| `pywrkr_connections` | ini | Default connection count. |

```ini
[pytest]
pywrkr_base_url = http://localhost:8080
pywrkr_duration = 10
pywrkr_connections = 20
```

`pywrkr_bench(url, **options)` takes any [`Config`](#library-usage) field, so the load shape is not
limited to connections and duration — `users`, `ramp_up`, `think_time`, `rate`, `scenario`,
`method`/`body`/`headers` all work. It returns the same `Result` object as `pywrkr.run()`.

**Feeding the baseline workflow.** `--pywrkr-json` writes one schema-valid file per test, which is
exactly what `pywrkr compare` reads:

```bash
pytest -m pywrkr --pywrkr-run --pywrkr-json perf-results/
pywrkr compare 'baselines/*.json' perf-results/tests-test_perf.py-test_health.json \
       --fail-on "p95 > +10%"
```

**Terminal summary.** After the run, every benchmark that executed is tabulated:

```
============================= pywrkr benchmarks =============================
Test                       Requests      Req/s        p50        p95        p99   Errors  Verdict
-------------------------------------------------------------------------------------------------
test_health_meets_slo        98,412    9,841.2     1.94ms     3.11ms     5.02ms    0.00%  PASS
test_search_under_budget     12,004      800.3    58.10ms   412.30ms   890.00ms    0.02%  FAIL
                                breached: p95 < 200ms
```

**pytest-xdist is refused, deliberately.** `--pywrkr-run` together with `-n` is a usage error, not
a missing feature: benchmarks running in parallel contend for the same CPU, sockets and target, so
four workers each opening 50 connections put 200 on the host while each reports 50. Every number
produced would be wrong in a way nothing downstream could detect. Run benchmarks in their own
non-parallel invocation:

```bash
pytest -n auto -m "not pywrkr"                  # the fast suite, in parallel
pytest -p no:xdist -m pywrkr --pywrkr-run       # the benchmarks, alone
```

**Zero cost when unused.** pytest imports every registered plugin at startup, so the plugin is a
top-level `pytest_pywrkr` module rather than `pywrkr.pytest_plugin` — anything under `pywrkr.`
would pull in the package `__init__` and its whole public API on every pytest run of any project
that merely depends on pywrkr. Nothing but pytest is imported at module scope; the benchmark
runner is imported inside the fixture that needs it.

See [`examples/test_perf_example.py`](examples/test_perf_example.py).

### OpenAPI Import

`har-import` covers "I can click through the app in a browser". For an API-first service there is
often no browser flow to record, but an OpenAPI document already exists — FastAPI and most modern
frameworks publish one for free.

```bash
# From a local spec (JSON or YAML, OpenAPI 3.0/3.1)
pywrkr openapi-import openapi.json -o scenario.json

# Straight from a running FastAPI app
pywrkr openapi-import http://localhost:8000/openapi.json -o scenario.json

# Filter, and opt in to mutating methods
pywrkr openapi-import spec.yaml --include '/api/v2' --exclude '/admin' \
       --method GET --method POST --tag public \
       --base-url https://staging.example.com --assert-status -o scenario.json
```

| Option | Description |
|--------|-------------|
| `-o`, `--output` | Write here instead of stdout |
| `--format` | `scenario` (default) or `url-file` |
| `--name` | Scenario name (default: the spec's `info.title`) |
| `--method` | Method to include; repeatable. **Default: GET and HEAD only** |
| `--include` / `--exclude` | Path regexes; repeatable. Exclude wins |
| `--tag` (`--tag-filter`) | Only operations carrying this tag; repeatable |
| `--base-url` | Override the spec's `servers[]` entry |
| `--assert-status` | Add `assert_status` from each operation's documented success code |
| `--think-time` | Scenario-wide think time between steps |
| `--timeout` | Timeout for fetching a remote spec |
| `--ssl-verify` / `PYWRKR_SSL_VERIFY`, `--ca-bundle FILE` / `PYWRKR_CA_BUNDLE` | Verify the spec host's TLS certificate (off by default, as for a benchmark; an `https` spec then prints a one-line NOTE). `--ca-bundle` implies `--ssl-verify` |
| `--allow-insecure-credentials` / `PYWRKR_ALLOW_INSECURE_CREDENTIALS` | Lab use only: send `user:password@` from an `https` spec URL without verification. Without it, such a fetch is refused (exit 64) |

The spec fetch follows at most 5 redirects, only to `http` or `https`, and never from `https` to `http`; a spec larger than 32 MiB is refused. A `user:password@` in the spec URL is sent as Basic auth on the first request only (it is dropped on every redirect) and never printed.

**It does not invent data.** That is the whole design. A spec says an endpoint takes a `user_id`;
it rarely says which user ids exist. Guessing produces a scenario that benchmarks a 404 handler,
which is worse than useless because it looks like it worked. So:

- Values come from the schema's `example`, then `default`, then the first `enum` value.
- A **required** parameter with none of those becomes `${placeholder}` and is listed at the end.
- An **optional** parameter with none of those is *omitted* — leaving it out is a request the spec
  explicitly allows, whereas `?q=string` is a different request that may take a different path.
- Request bodies are the opposite case: the shape has to match for the request to be accepted at
  all, so missing optional fields get type-appropriate stubs. A missing **required** field still
  becomes a placeholder. A `format: uuid` field becomes `${uuid()}`, not a fixed value — a
  constant uuid would make every virtual user collide.
- **Credentials are never invented.** `securitySchemes` produces a templated
  `Authorization: Bearer ${token}` or an apiKey header, plus printed guidance.

The report goes to **stderr**, so `pywrkr openapi-import spec.json > scenario.json` still yields
valid JSON:

```
Authentication (no credentials were invented):
  - `bearerAuth` is HTTP bearer: the Authorization header is templated as `${token}`.

Needs input -- 2 value(s) the spec did not supply. Each is a ${placeholder}; bind them
with --data or an earlier extract step:
  - listWidgets: query `cursor` -- required, and the spec gives no example/default/enum
  - getWidget: path `widgetId` -- required, and the spec gives no example/default/enum

Skipped:
  - 2 mutating operation(s) (POST/PUT/PATCH/DELETE). Only safe methods are generated by
    default; add --method POST to include them.
```

Bind the placeholders with a [data set](#data-driven-testing) or an earlier
[`extract`](#scripted-scenarios) step, and the scenario is ready to run.

**Safe methods only by default.** Generating a scenario that DELETEs its way through an API
because the spec documented the endpoint is not a helpful default; naming `--method DELETE` makes
it a conscious choice. The count of operations skipped this way is reported, not hidden.

**Limits.** Swagger 2.0 is rejected with a pointer to a converter rather than half-translated —
its parameter model differs enough that a partial translation would silently drop request bodies.
`$ref` resolution is single-document; bundle first (e.g. `redocly bundle`) for multi-file specs.
Which POST feeds which GET is not inferred — placeholders plus `extract` cover that by hand.
Path keys that do not start with `/` are skipped and listed under Skipped, because a key such as
`.evil.example/x` would change the target host.

**Text from the spec is data.** Only placeholders the importer makes itself (`${widgetId}` for a
required parameter with no example, `${uuid()}`, `${token}`) stay live. A parameter example that
looks like `${id}` is percent-encoded into the URL, and a `servers[].url` or `--base-url` that is
not an absolute http(s) URL without spaces or control characters is ignored (a `--base-url` is an
error, exit 64). pywrkr's template syntax has no escape for a literal `${`, so an operation whose
path key, header parameters, or request body (keys or values) contain `${` is skipped and listed
under Skipped with the place that held it, never the value. Add such a request to the scenario by
hand if you want it. A relative `servers[].url` such as `/v1` is ignored too; pass `--base-url`.

See [`examples/openapi-widget-api.json`](examples/openapi-widget-api.json) and the scenario it
generates, [`examples/openapi-import-scenario.json`](examples/openapi-import-scenario.json).

### Data-Driven Testing

Identical payloads systematically overstate cache performance and understate database and
session-store load. A scenario can declare named **data sets** so every virtual user works from
its own row:

```yaml
data:
  users:
    file: users.csv        # or users.json (a list of flat objects)
    strategy: unique       # loop | sequential | random | unique
steps:
  - name: login
    method: POST
    path: /auth/login
    body: '{"user": "${users.username}", "pass": "${users.password}"}'
```

```bash
pywrkr --scenario examples/scenario-data-driven.json -u 100 -d 60

# Or attach a data set from the CLI, without touching the scenario file:
pywrkr --scenario flow.json --data users=users.csv --data-strategy users=unique -u 100 -d 60
```

Each user draws one row per data set at the **start of every iteration** and references its
columns as `${dataset.column}`, anywhere templating works — path, headers, and body.

**Strategies** — the cursor is shared by all users in a run, so `unique` really is unique rather
than unique-per-user:

| Strategy | Behavior |
|----------|----------|
| `loop` (default) | Rows handed out round-robin, wrapping around forever |
| `sequential` | Like `loop`, but users stop when the rows run out |
| `random` | A uniformly random row per iteration, with replacement |
| `unique` | Each row used at most once for the whole run; users stop when spent |

`unique` is checked **before the run starts**: if there are fewer rows than the load needs — one
per virtual user, and one per iteration when `-n` fixes the request count — pywrkr refuses to
start rather than quietly running short. In distributed mode the master hands each worker a
disjoint slice of the rows, so `unique` and `sequential` stay globally unique across nodes.

**File format.** CSV needs a header row, which supplies the field names; values are strings. JSON
must be an array of flat objects; scalars keep their JSON spelling (`true`, not `True`). Relative
`file:` paths resolve against the scenario file's own directory, so a scenario and its data travel
together. Rows are read into memory once at startup — fine for the hundreds-of-thousands range,
but streaming very large files is deliberately not supported.

### Built-in Template Functions

Available anywhere `${...}` works, with no data file needed:

| Function | Expands to |
|----------|-----------|
| `${uuid()}` | A random UUID4 |
| `${randint(1,100)}` | A random integer in the inclusive range |
| `${randstr(12)}` | A random alphanumeric string of that length (at most 1048576) |
| `${counter()}` / `${counter(name)}` | A run-wide counter starting at 1; named counters are independent |
| `${now()}` / `${now(unix)}` | ISO 8601 UTC timestamp / epoch seconds |

```json
{ "reference": "order-${counter(orders)}", "id": "${uuid()}", "placed_at": "${now()}" }
```

Counters are shared across virtual users, so `counter()` is strictly monotonic for the run rather
than restarting per user. Unknown functions and nonsense arguments (`${randint(9,1)}`) are
rejected when the scenario file loads, naming the step — not once per request mid-run.

There is deliberately no expression language: no arithmetic, no conditionals, no nesting.

Working example: [`examples/scenario-data-driven.json`](examples/scenario-data-driven.json) with
[`examples/users.csv`](examples/users.csv).

### Sessions & Cookies

In user-simulation and scenario modes every virtual user gets **its own cookie jar**, so
`Set-Cookie` is stored and replayed for that user across steps and iterations. Cookie-session
logins — the most common form of web auth — work without any correlation setup:

```bash
# The server sets a session cookie on /login; each user carries its own from then on
pywrkr --scenario examples/scenario-cookie-session.json -u 100 -d 60
```

This also means N virtual users look like N distinct clients to the target, which matters for
anything keyed on identity: session-store load, sticky-session balancing, per-user rate limits,
and cache hit rates.

| Setting | Where | Effect |
|---------|-------|--------|
| default | — | one cookie jar per virtual user, kept for the whole run |
| `session: fresh_per_iteration` | scenario file | empty the jar at the start of each iteration, so every pass is a brand-new visitor |
| `--no-session-cookies` | CLI | ignore `Set-Cookie` entirely; only the static `-C` cookies are sent |

**Static `-C` cookies** are sent on every request in every mode. They travel in the request's
`Cookie` header rather than the jar, so they survive `session: fresh_per_iteration` and are
unaffected by `--no-session-cookies`. A server-set cookie of the same name is sent alongside them.

**IP-address targets:** cookie jars normally refuse to store cookies for a bare IP host, which
would silently disable sessions against the `http://127.0.0.1:8080` targets load tests usually
point at. pywrkr detects an IP literal in the target URL and opens the jar (`unsafe`) for it, so
loopback and internal-IP targets behave like named hosts.

**Plain connection mode** (`-c`/`-d`, no `-u`) is unchanged: there is no per-user identity to
isolate, so it keeps the client library's default jar. `--no-session-cookies` still applies.

**Distributed mode:** jars live per virtual user inside each worker process. There is no shared
session state between worker nodes, so a session started on one node is never continued on another.

### Skipping the Response Body

`--no-read-body` releases the connection instead of reading the response body, for runs where
nothing looks at it.

By default each response body is read in full and held in memory until the request is done, with
no size cap, so a target that returns very large bodies makes the client hold them. Use
`--no-read-body` when nothing needs the body.

```bash
pywrkr --no-read-body -c 100 -d 30 http://localhost:8080/large.json
```

**Read this before using it.** The flag is opt-in because it is not the straightforward win it
sounds like. Measured against a local server, three variants of the send path differing only in body
handling — `read` (the default), `release` (this flag), and a control that waits for the body without
building an object:

| payload | `--no-read-body` vs default | control: wait, but don't build the object |
|---------|-----------------------------|--------------------------------------------|
| 0.1 KiB | rps **+4.6%**, p95 −4.2% | rps **−0.9%** |
| 123 KiB | rps **+5.3%**, p95 −5.2% | rps **−5.0%** |
| 1.2 MiB | rps **−15.5%**, p95 +18.5% | — |

Three things follow, and they are the whole story:

1. **Avoiding the allocation saves nothing.** That is what the control isolates: skip building the
   bytes object but still wait for the body, and it is *slower* at every size. `await resp.read()` is
   already an efficient bulk read.
2. **The gain is the run no longer timing the response.** `release()` returns before the body has
   arrived, so the measured latency stops including receipt. That is why p95 "improves" on a 0.1 KiB
   body, where there is nothing to copy — a gain that does not scale with payload size is not a
   saving on payload handling.
3. **On large payloads it loses outright** — 15% slower at 1.2 MiB, because the un-awaited drain
   contends with the next request.

The bytes cross the wire either way: an HTTP/1.1 keep-alive connection has to be drained before it
can carry the next response, so there was never bandwidth to save.

If you want it anyway, what it does is honest about itself:

- `total_bytes` and `transfer_per_sec_bytes` count only what was read, and `--json` records
  `config.read_body: false` so a zero is never ambiguous. A compressed body that is
  read is counted decoded; see [Transfer and compressed responses](#transfer-and-compressed-responses).
- `pywrkr compare` warns when one run read bodies and the other did not, instead of reporting the
  transfer-rate collapse as a regression.
- **Anything that inspects the body reads it regardless**: a step with an `extract` rule or a body
  assertion (`assert_body_contains`, `assert_body_regex`, `assert_json`), plus `--verify-length` and
  `-v 3`. The decision is per step, so a scenario can mix both kinds. The flag cannot silently break
  a flow that depends on response content.
- `--http2` (the httpx backend) is unaffected: its non-streaming send has already read the body by
  the time it returns, so there is nothing to skip.

### Cache-Busting Mode

Append `-R` to any mode to bypass HTTP caches by adding a unique query parameter to each request:

```bash
pywrkr -R -u 300 -d 120 https://example.com/
# Each request hits: https://example.com/?_cb=<unique-uuid>
```

This is useful for testing origin server performance without CDN/proxy cache interference.

### Rate Limiting Mode

Instead of sending requests as fast as possible, `--rate` sends them at a controlled, constant rate. This is critical for SLA testing and finding exact server breaking points.

```bash
# Constant 500 req/s for 30 seconds
pywrkr --rate 500 -d 30 http://localhost:8080/

# Rate with request count: 50 req/s, stop after 200 requests
pywrkr --rate 50 -n 200 http://localhost:8080/

# Rate limiting with multiple connections (rate is global, shared across all workers)
pywrkr --rate 100 -c 10 -d 60 http://localhost:8080/

# Combine with user simulation (applies when think_time is 0)
pywrkr --rate 200 -u 50 -d 120 --think-time 0 http://localhost:8080/
```

**Rate Ramp** (`--rate-ramp`): Linearly increase the rate over the test duration. This is useful for finding the exact breaking point automatically:

```bash
# Start at 100 req/s, linearly increase to 1000 req/s over 60 seconds
pywrkr --rate 100 --rate-ramp 1000 -d 60 http://localhost:8080/
```

At `--rate 500`, the tool sends one request every 2ms. If the server cannot keep up (latency exceeds the interval), requests queue up -- this is expected and useful for identifying saturation points.

The rate is a *schedule*, not a per-request sleep: each slot is the point at which one more request has accrued along the curve, computed from the previous slot, so a ramp or a traffic profile is followed at any `-c` — the number of connections bounds how many slots can be in flight, not the rate. A phase where the curve asks for 0 requests/s (a `step:levels=200,0,200` middle level, a `sine` trough) sends nothing, except a request whose slot straddled the boundary. After a stall of the server or the client the limiter catches up at most 0.1 s of the schedule; the rest of the missed requests is not sent and shows up as a shortfall.

**Comparison with default "max throughput" mode:**

| Mode | Use Case |
|------|----------|
| Default (no `--rate`) | Find maximum throughput; stress test |
| `--rate N` | SLA validation; controlled load; latency-under-load testing |
| `--rate N --rate-ramp M` | Find breaking point; gradual load increase |
| `--rate N --traffic-profile P` | Realistic traffic patterns (sine, spikes, CSV replay) |

Results include "Target RPS" vs "Actual RPS" and "Rate Limit Waits" count (how many times the limiter had to slow down a worker). "Actual RPS" is measured over the `-d` send window (for `-n`, over the rate limiter's send span), so a run that spends extra time draining in-flight requests does not look short (the report prints `Rate Window: 1.000s of 1.335s (in-flight drain excluded)` when the two differ). When the target is missed by more than 10 % — or by more than `--fail-on-rate` allows — the report says so after the totals: `WARNING: achieved 43.00 rps of the 200.00 target (78% of the requested load was not sent). Raise --connections (or lower --rate) if the target matters.` In `-u` mode it suggests `--users` or a lower `--think-time` instead, since `--connections` does not apply. For a `--rate-ramp` or `--traffic-profile` run the target is the average the limiter intended, `target_rps` in the JSON stays the base `--rate`, and `rate_shortfall_pct` is measured against `rate_verdict.target_rps`; the warning gives the same advice as for a flat rate (raise `--connections` or lower `--rate`). An absolute profile (`step` levels, a CSV of rates) runs in full on every worker, so a distributed master multiplies its target by the number of workers. `--fail-on-rate 95` makes the shortfall fail the run (exit `1`), in single-node and distributed runs alike, with a threshold breach `2` still taking precedence; an interrupted run is not judged. The `--json` file records `rate_verdict` (window, target, achieved, shortfall, tolerance, `passed`, `fail_on_rate`, `floor_failed`) alongside `target_rps`, `rate_achieved` and `rate_shortfall_pct`, and `config.fail_on_rate`.

### Traffic Profiles

Shape your test traffic to match real-world patterns using `--traffic-profile`. Requires `--rate` (base/peak rate) and `-d` (duration).

```bash
# Sine wave: smooth oscillation up to 1000 req/s, 3 cycles
pywrkr --rate 1000 -d 120 --traffic-profile "sine:cycles=3,min=0.2" http://localhost:8080/

# Step function: jump between discrete load levels
pywrkr --rate 1000 -d 90 --traffic-profile "step:levels=100,500,1000" http://localhost:8080/

# Spike: baseline at 20% with 5x bursts every 10 seconds
pywrkr --rate 200 -d 60 --traffic-profile "spike:interval=10,multiplier=5" http://localhost:8080/

# Business hours: 24h daily pattern compressed into test duration
pywrkr --rate 2000 -d 300 --traffic-profile business-hours http://localhost:8080/

# CSV replay: replay real production traffic from a file
pywrkr --rate 1000 -d 300 --traffic-profile "csv:traffic.csv" http://localhost:8080/
```

**Distributed runs are shaped too.** The profile travels to every worker, so `--master
--traffic-profile sine` really does produce a sine across the cluster. A `csv:` profile sends its
parsed points rather than the path — the workers do not need the master's file.

**Built-in profiles:**

| Profile | Pattern | Use case |
|---------|---------|----------|
| `sine` | Smooth wave | Gradual load changes, auto-scaling tests |
| `step` | Discrete jumps | Testing specific load tiers |
| `sawtooth` | Repeated ramps | Repeated warm-up behavior |
| `square` | On/off toggle | Sudden load change recovery |
| `spike` | Periodic bursts | Flash sale / viral event simulation |
| `business-hours` | Day/night curve | Realistic daily traffic patterns |
| `csv:file` | Custom curve | Replaying real production traffic |

**CSV format:** Two columns — `time_sec,rate` (absolute RPS) or `time_sec,multiplier` (factor applied to `--rate`). Values are linearly interpolated between points. Rates and multipliers must be finite and not negative, and times must be finite and not decrease; otherwise the run exits with 64 before sending traffic. A repeated time is a step: the rate is not interpolated across it, and from that time on the last of those rows applies (any rows between them are ignored).

### Latency Breakdown

Use `--latency-breakdown` to see where each request spends its time. This breaks down latency into individual phases using aiohttp's tracing infrastructure:

```bash
# Show latency breakdown for each phase
pywrkr --latency-breakdown -n 1000 -c 50 https://example.com/

# Combine with JSON output
pywrkr --latency-breakdown --json results.json -d 30 https://example.com/
```

Output includes averages with min/max/p50/p95 for each phase:

```
======================================================================
  LATENCY BREAKDOWN (averages)
======================================================================
    DNS Lookup:              2.15ms  (min=1.20ms, max=5.30ms, p50=2.00ms, p95=4.10ms)
    TCP Connect:            58.01ms  (min=50.00ms, max=73.50ms, p50=56.00ms, p95=68.20ms)
    TLS Handshake:              n/a
    TTFB:                   89.12ms  (min=60.00ms, max=150.00ms, p50=85.00ms, p95=130.00ms)
    Transfer:               34.56ms  (min=20.00ms, max=80.00ms, p50=30.00ms, p95=65.00ms)
    Total:                 183.84ms  (min=131.20ms, max=308.80ms, p50=174.00ms, p95=267.30ms)

    New Connections:    50
    Reused Connections: 950

    Note: TCP Connect includes the TLS handshake.
```

A phase that no sampled request measured shows `n/a`, not `0.00us`: DNS, connect and TLS are measured
only on a request that opened a connection, so a run that reused one connection throughout has none.
The default client (aiohttp) reports TCP connect and TLS as one step, so **TLS Handshake is always
`n/a`** and, on an `https://` or `wss://` target, **TCP Connect includes the TLS handshake** (the
report says so in a note). pywrkr does not estimate the TLS time. The `latency_breakdown` values in
`--json` are unchanged: a TLS entry stays at `0.0`, and a phase that is `n/a` here has a maximum of `0`
there.

With `--html-report`, the Latency Breakdown card shows the same per-phase table (Phase, Avg, Min, p50,
p95, Max, and the new and reused connection counts) below the chart of averages, with the same strings
as the terminal. Phases that were not measured read `n/a` in the table and are left out of the chart,
including the ones the HTTP/2 backend cannot observe (the terminal omits those lines).

**Phases:**
- **DNS Lookup** -- Time to resolve the hostname via DNS
- **TCP Connect** -- Time to establish the TCP connection
- **TLS Handshake** -- Always `n/a` with the default client, which includes TLS in TCP Connect (see above)
- **TTFB** -- From the request headers being sent to the response headers arriving
- **Transfer** -- From the response headers arriving to the body being fully read

A request whose body is never read -- a step that only checks the status code, for instance --
reports no transfer phase at all rather than `0.00ms`, so the aggregate is not diluted by a phase
that never ran.

**Redirects are measured, not followed.** A `301` or `302` is reported as the status it is, the
latency covers that one hop, and the bytes come from the host you named. The same rule covers
WebSocket handshakes, in `ws://` runs and in scenario `ws:` steps: a redirected handshake fails and
is counted under its status (`ws_handshake_302`, or `WSHandshake 302` for a step).
`--follow-redirects` opts in to following them on either backend and for WebSocket — at which point
a redirect chain is timed as one request, the intermediate status codes disappear, and the server
decides which host is under test. Custom headers (`-H`, scenario step headers and the `-A`
credential) follow a redirect only while the scheme, host and port stay those of the first request;
from the first hop that changes one of them, `http` to `https` included, they are left off for the
rest of the chain. `Content-Type` is always kept, cookies behave as the client library handles them,
and a body that a `307` or `308` repeats is still sent to the new host. The report counts the
redirects that left the origin without the headers (`redirect_headers_withheld` in the JSON). The
Prometheus push (`--prom-remote-write`) never follows redirects, whatever the flag says: a
Pushgateway behind a redirect makes the export fail (exit code 4), so give the final URL.

**Connection reuse:** When keep-alive is enabled (the default), most requests reuse existing connections. A reused connection records 0 for DNS/Connect/TLS, so those figures are averages over all sampled requests, and a phase no request measured shows `n/a`. The breakdown reports how many connections were new vs. reused.

When `--json` is used, the breakdown data is included in the JSON output under the `latency_breakdown` key.

### Auto-Ramping / Step Load (Autofind)

Automatically increase load until the server's capacity is found. The `--autofind` flag starts with a small number of users, runs short tests at increasing load levels, and uses binary search to pinpoint the maximum sustainable load.

```bash
# Find max capacity with default thresholds (1% error rate, 5s p95)
pywrkr --autofind https://example.com/

# Custom thresholds: 0.5% error rate, 2s p95, 15s steps
pywrkr --autofind --max-error-rate 0.5 --max-p95 2.0 \
    --step-duration 15 https://example.com/

# Start from 50 users, up to 5000, multiply by 1.5x each step
pywrkr --autofind --start-users 50 --max-users 5000 \
    --step-multiplier 1.5 https://example.com/

# Save detailed results to JSON
pywrkr --autofind --json autofind_results.json https://example.com/

# With cache-busting and custom think time
pywrkr --autofind -R --think-time 0.5 https://example.com/
```

**How it works:**

1. Start with `--start-users` (default: 10) virtual users
2. Run a short test (`--step-duration`, default: 30s) at that load
3. Check if error rate exceeds `--max-error-rate` or p95 latency exceeds `--max-p95`
4. If OK, multiply users by `--step-multiplier` (default: 2x) and repeat
5. If thresholds exceeded, binary search between the last good and first bad user count
6. Report the maximum sustainable load with a summary table

**Example output:**

```
============================================================
  AUTOFIND RESULTS
============================================================
  Maximum sustainable load: 280 users

  Step Results:
  Users |      RPS |     p50 |     p95 |     p99 | Errors | Status
     10 |      9.8 |   120ms |   180ms |   200ms |   0.0% | OK
     20 |     19.5 |   125ms |   190ms |   220ms |   0.0% | OK
     40 |     38.2 |   130ms |   250ms |   300ms |   0.0% | OK
     80 |     75.1 |   180ms |   400ms |   600ms |   0.0% | OK
    160 |    140.2 |   350ms |    1.2s |    2.1s |   0.0% | OK
    320 |    135.5 |    2.1s |    8.5s |   15.2s |   5.2% | FAIL
    240 |    138.1 |   800ms |    3.2s |    5.1s |   0.8% | OK
    280 |    136.8 |    1.1s |    4.8s |    7.2s |   0.9% | OK
    300 |    135.2 |    1.5s |    5.5s |    9.1s |   1.2% | FAIL
============================================================
```

**Autofind options:**

| Flag | Description |
|------|-------------|
| `--autofind` | Enable auto-ramping mode |
| `--max-error-rate` | Stop when error rate exceeds this percent (default: 1.0) |
| `--max-p95` | Stop when p95 latency exceeds this in seconds (default: 5.0) |
| `--step-duration` | Duration of each step test in seconds (default: 30) |
| `--start-users` | Starting number of users (default: 10) |
| `--max-users` | Maximum users to try (default: 10000) |
| `--step-multiplier` | Multiply users by this each step (default: 2.0) |

**Each step sizes its connection pool to that step's user count**, so the ramp measures the server
rather than the load generator. A pool smaller than the offered load makes virtual users wait for a
free connection, and that wait is inside the recorded latency — a 100 ms handler driven by 50 users
through a 10-connection pool reports a p95 of ~2.4 s and ends the ramp at a ceiling pywrkr itself
created. `-c` still applies when it asks for a *larger* pool than the step needs; it is never
allowed to shrink the pool below the user count.

The same trap exists outside autofind: `-u 50` with the default `-c 10` and no think time queues on
the client, and pywrkr now warns when that happens. Think time is what lets users share a smaller
pool — without it, size `-c` to `-u`.

### SLO-Aware Thresholds

Define pass/fail criteria for your benchmarks. If any threshold is breached, pywrkr exits with code 2 — making it usable in CI/CD pipelines.

```bash
# Single threshold
pywrkr --threshold "p95 < 300ms" -c 100 -d 30 http://localhost:8080/

# Multiple thresholds
pywrkr \
    --th "p95 < 300ms" \
    --th "p99 < 1s" \
    --th "error_rate < 1%" \
    --th "rps > 100" \
    -c 100 -d 30 http://localhost:8080/
```

**Supported metrics:**
- `p50`, `p75`, `p90`, `p95`, `p99` — latency percentiles
- `p99.9`, `p99.99` — tail latency percentiles, recorded only for runs with at least 1,000 and 10,000
  latency samples; with fewer, the threshold fails as `not measured` (also as `step:<name> p99.9 < 1s`)
- `avg_latency`, `max_latency`, `min_latency`, `median_latency`, `stdev_latency` — latency aggregates
- `error_rate` — error percentage (e.g., `error_rate < 1%` or `error_rate < 1`)
- `rps` — requests per second
- `total_requests`, `total_errors` — request and error counts
- `total_bytes` — decoded body bytes received (a gzip body is counted after decompression, see
  [Transfer and compressed responses](#transfer-and-compressed-responses)); `transfer_rate` — the same
  per second
- `duration` — run time in seconds
- Aliases: `mean_latency` (`avg_latency`), `p50_latency` (`p50`), `requests_per_sec` (`rps`)

These are the same names `--fail-on` accepts, and `summary --threshold` takes the same list. A
rejected expression prints the valid metrics, aliases and operators.

**Operators:** `<`, `<=`, `>`, `>=`, `==`. `==` applies to the counts (`total_requests`,
`total_errors`, `total_bytes`) and `error_rate`; use `<=` or `>=` for anything else.

**Units:** latency metrics, `duration` and `stdev_latency` take `ms` (milliseconds), `s` (seconds)
or `us` (microseconds); the default is seconds if no unit, with a warning. `error_rate` takes an
optional `%`. `rps`, the counts, `total_bytes` and `transfer_rate` take a bare number only (bytes
for the two byte metrics); `ms`, `s`, `us` and `%` are rejected on them. The `step:<name>` form
keeps its own, shorter list: percentiles, `avg_latency`, `max_latency`, `min_latency`,
`error_rate` and `rps`, with `<`, `<=`, `>` and `>=` only (no `==`).

`error_rate == N%` compares with a tolerance of 1e-9 on the percent scale, so `7` errors in `25`
requests equals `28%`. `duration` is compared as written to the results file (rounded to
milliseconds), but a run overshoots `-d` by a few milliseconds, so `duration <= 2s` on a `-d 2` run
can still fail; leave a margin.

**Example output:**
```
======================================================================
  SLO THRESHOLDS
======================================================================
    p95 < 300ms         Actual: 245.00ms       PASS
    p99 < 1s            Actual: 820.00ms       PASS
    error_rate < 1%     Actual: 0.00%          PASS
    rps > 100           Actual: 523.45         PASS

  Result: ALL THRESHOLDS PASSED
```

**CI usage:**
```bash
pywrkr --th "p95 < 500ms" --th "error_rate < 0.1%" \
    -c 50 -d 60 http://api.staging/health || echo "Performance regression detected!"
```

### Observability Export

Export benchmark metrics directly to your observability stack.

#### OpenTelemetry

```bash
pip install pywrkr[otel]
pywrkr --otel-endpoint http://localhost:4318 \
    --tag environment=staging --tag build=$(git rev-parse --short HEAD) \
    -c 100 -d 30 http://localhost:8080/
```

`--otel-endpoint` takes the collector's base URL (`http://localhost:4318`), and pywrkr posts to its
`/v1/metrics` signal path; a URL that already has a path, such as `http://collector:4318/v1/metrics`
or a gateway's own route, is used as given. If the collector refuses a batch (a wrong path, for
example, answers 404), the export is reported as failed rather than silently dropped. A redirect
(3xx) is never followed, so `OTEL_EXPORTER_OTLP_HEADERS` are not sent to the host it names; it is a
failed export too. Point `--otel-endpoint` at the final URL.

Exports gauges and counters: `pywrkr.requests.total`, `pywrkr.errors.total`, `pywrkr.requests_per_sec`, `pywrkr.latency.p50/p95/p99/mean/max`, `pywrkr.transfer_bytes_per_sec`, `pywrkr.duration_sec`.

#### Prometheus Remote Write (Pushgateway)

```bash
pywrkr --prom-remote-write http://pushgateway:9091 \
    --tag region=us-east-1 --tag service=api \
    -c 100 -d 30 http://localhost:8080/
```

Uses stdlib `urllib` — no extra dependencies. Pushes metrics in Prometheus text format to `{endpoint}/metrics/job/pywrkr`.

The endpoint may carry credentials as `http://user:password@pushgateway:9091` (percent-encode special
characters); they are sent as HTTP Basic authentication and are removed from logs, `--json`, HTML
reports and summaries, including any value in the endpoint's query string. Both `--otel-endpoint`
and `--prom-remote-write` are checked at startup: an endpoint with a scheme other than http or
https, no host, or whitespace in it exits 64 before the run starts.

#### Live streaming during the run (`--export-interval`)

By default metrics are pushed **once, at the end**. For the runs where observability matters most
— a 30-minute soak, an autofind ramp, a traffic profile — that leaves you blind until it's over,
and a killed run exports nothing at all. `--export-interval` streams snapshots as the run happens:

```bash
pywrkr --otel-endpoint http://collector:4318 --export-interval 10 \
    --tag test=soak-v2 --rate 500 -d 1800 https://api.example.com/
```

**Counters stay cumulative** (`pywrkr_requests_total`, `pywrkr_errors_total`), so Prometheus
`rate()` and OTel deltas work normally. **Percentiles are windowed** — computed over the last
interval only, so a spike 25 minutes ago is not still dragging your current p95 around. The
run-cumulative percentiles are still what the end-of-run export carries.

Each streamed snapshot is labelled `export="interval"`, and the one emitted at shutdown
`export="final"`, so a dashboard can separate live points from the closing state. **A run
interrupted with Ctrl-C still emits that final snapshot**, so an aborted soak leaves its last
state in the TSDB rather than a cliff.

**A slow collector never slows the run.** Sampling and sending are separate tasks joined by a
bounded queue: if the endpoint is unreachable, snapshots are dropped rather than backing up into
the request path, and the count is reported at the end —

```
  Streaming export: 0 snapshot(s) exported, 3 never delivered (collector unresponsive)
```

— never a silent success. Measured cost against an unreachable collector: ~1% of throughput.

Without `--export-interval` nothing changes: one export at the end, exactly as before.

**Grafana walkthrough.** Point pywrkr at a collector that writes to your Prometheus, then graph:

| Panel | Query |
|-------|-------|
| Achieved throughput | `rate(pywrkr_requests_total[1m])` |
| Error rate | `rate(pywrkr_errors_total[1m]) / rate(pywrkr_requests_total[1m])` |
| Windowed p95 | `pywrkr_latency_p95_ms{export="interval"}` |
| Target vs achieved | `pywrkr_requests_per_sec` against your `--rate` |

Put those beside your service's own dashboards and a latency spike lines up with the deploy, GC
pause, or scaling event that caused it — while the test is still running. With `--autofind`, every
snapshot carries a `step_users` label, so each step of the ramp is a separable series instead of
one smeared line.

#### Test Metadata Tags

Tags are attached to all exported metrics and included in JSON output:

```bash
pywrkr --tag environment=production --tag build=v2.1.0 \
    --tag region=eu-west-1 --tag test_name=api_stress \
    --json results.json -c 100 -d 30 http://localhost:8080/
```

#### Distributed streaming

`--export-interval` works on a distributed run too. The master merges what the workers report and
exports the cluster-wide view on its own interval, so a multi-node soak is visible live rather than
only after it finishes:

```bash
# On the master (and the same secret on every worker)
export PYWRKR_WORKER_SECRET='<shared secret>'  # e.g. from: openssl rand -hex 32
pywrkr --master --expect-workers 4 --export-interval 10 \
       --otel-endpoint http://collector:4318/v1/metrics \
       -u 4000 -d 1800 https://api.example.com/
```

Nothing extra is needed on the workers: the master asks for progress in the config it already
sends, and only when it has somewhere to put the data. A run without an export endpoint puts no
extra traffic on the wire, and an older master simply never asks.

Only the master exports; workers push nothing to the collector, so the series are never duplicated.
Master streaming exports carry `role="master"` and a `workers_reporting` count, and
`export="final"` marks the closing snapshot — which is what leaves
a run killed mid-flight with its last state rather than nothing. After the run the master also
exports the merged result (tagged `role="master"`, no `export` label), with or without
`--export-interval`. A failed push, streaming or final, makes the master exit `4` (when nothing
else fired) and is listed in `export_errors`.

Two things worth knowing about the numbers:

- **Counters are the sum of each worker's latest report**, so they stay monotonic however the
  workers' intervals interleave. A counter that goes backwards makes `rate()` report negative
  throughput.
- **Percentiles come from the workers' pooled samples**, not from averaging their percentiles —
  which is not a meaningful operation. Each worker sends a capped, evenly-strided sample of its
  interval so throughput cannot turn one window into an unbounded payload.

A worker that stops reporting keeps its completed requests in the cumulative totals but drops out
of the current window, with a warning naming it. Its traffic really happened; it just cannot speak
for the interval it missed.

### Multi-URL Mode

Test multiple endpoints in a single benchmark run using a URL file:

```bash
# Create a URL file (one URL per line)
cat urls.txt
http://localhost:8080/api/users
http://localhost:8080/api/products
http://localhost:8080/api/orders

# Run benchmark against all URLs
pywrkr --url-file urls.txt -c 50 -d 30
```

| Flag | Description |
|------|-------------|
| `--url-file` | Path to file containing URLs to test, one `[METHOD] URL` per line. A space in a URL must be written as `%20`; any other text after the URL is an error |

Requests are distributed across all URLs. Results include per-URL breakdowns alongside aggregate statistics.

With two or more entries, `--html-report r.html` and `-e r.csv` write `r-1.html`, `r-2.html`, `r-1.csv`, … (N is the endpoint's 1-based `index` in `--json`) and do not create `r.html` or `r.csv`; one entry keeps the path as given, and `--json` stays one combined file.

The `--json` file lists each endpoint under `endpoints`. `compare` and `--baseline` (including
`summary --baseline` and `summary --fail-on`) take a single-run file, so they refuse a `--url-file`
result (exit `64`); plain `summary` and the GitHub Action still accept it: `--threshold` is
evaluated per endpoint (any endpoint that breaches fails the run, exit `2`), and the report shows
the endpoint count, the total requests and one row per endpoint. Without `--threshold` they only
report. Extract one endpoint with `jq` (the array index is 0-based; the `index` field in each entry
is 1-based) and use that file instead:

```bash
jq '.endpoints[0]' multi.json > first.json
pywrkr compare baseline-first.json first.json
```

With `--threshold`, each endpoint's `SLO Threshold Results (GET <url>)` table is followed at the end
by the comparison summary, which gains an `SLO` column (`PASS`/`FAIL`; a metric that could not be
measured counts as `FAIL`) and a line such as `Thresholds: 1 of 2 endpoints breached (#1)` or
`Thresholds: all 2 endpoints passed` (`the endpoint passed` for a single one). The same endpoints are listed in the JSON as
`thresholds_failed_endpoints`.

#### Baselines per endpoint

`--save-baseline` and `--baseline` work with `--url-file`. Each endpoint gets its own verdict, so a
slow `/checkout` is named even when `/health` is fine.

```bash
# Save: one file with every endpoint (the same document as --json)
pywrkr --url-file urls.txt -c 50 -d 30 --save-baseline baseline.json

# Gate: each endpoint is compared with the baseline endpoint that has the same key
pywrkr --url-file urls.txt -c 50 -d 30 --baseline baseline.json --fail-on 'p95 > +10%'
```

The output has the usual comparison block per endpoint (titled `BASELINE COMPARISON: #2 GET <url>`)
and a closing `BASELINE:` line that names the endpoints that failed. With `--compare-format json`
the comparison is one object with an entry per endpoint in `endpoints`, plus `new_endpoints`,
`removed_endpoints` and `not_run_endpoints`. The baseline is also this run's `--json` file: any
`--url-file --json` file can be used as one. Files from 3.0.0 or earlier do not match endpoints with
a query string, because their redacted URLs lack the parameter names; save a new baseline instead.

**Matching.** An endpoint is its method plus its redacted URL, `GET http://host/path?id=<redacted>`.
Reordering the URL file changes nothing. A rotated token or other query value still matches, and no
credential reaches the key, the saved file or any output as far as pywrkr's redaction goes: userinfo,
query values, `;params` and fragments are kept out. **A secret in a path segment (`/key/SECRET`) is
not redacted**, here or in any other output. The limits that follow from this:

- Two entries with the same key (the same URL twice, or URLs that differ only in query values,
  userinfo, `;params` or fragment) are rejected with exit `64` before any request, for both flags.
  Use separate URL files. Without `--baseline` and `--save-baseline` such a file still runs.
- `--baseline` must name one file. A glob is rejected (exit `64`); averaging per endpoint is not
  supported. The same file for two of `--baseline`, `--save-baseline` and `--json` is rejected too.
- A single-run baseline is rejected for a `--url-file` run (exit `64`), and a `--url-file` baseline
  for a single run. `compare`, `summary` and the GitHub Action's `baseline` input still take
  single-run files and refuse a `--url-file` result.

**Endpoints that are new or removed are reported, not gated (unless you use `--strict-config`).** A typo, or a changed host, drops an
endpoint from the gate: it shows up as `NEW` (in the run, not in the baseline) and the old one as
`REMOVED`, and the exit code does not change. Read these lines, or use `--strict-config`, which makes
them fail with exit `1`. They are printed in every `--compare-format` (as bullets in `markdown`, as
`new_endpoints` and `removed_endpoints` in `json`) and as a `WARNING` on stderr.

| Case | Default | `--strict-config` |
|------|---------|-------------------|
| Endpoint not in the baseline (`NEW`) | Reported, not gated, exit `0` | Exit `1`, and the line says so |
| Baseline endpoint not in the URL file (`REMOVED`) | Reported, exit `0` | Exit `1` |
| No endpoint matches and `--fail-on` is set | Exit `3` (nothing was evaluated) | Exit `1` |
| Config differs (for example `-c`) | Warning | Exit `1`, even if that endpoint also regressed (the gate's own code for it is `1`, not `3`) |
| Run interrupted before an endpoint ran | Listed as `NOT RUN`, never as `REMOVED` | Exit `130` |

**Exit codes.** A regressed endpoint gives `3`, a missing or unreadable baseline gives `1` (after
the run, as for a single run; the save still happens), an interrupted run `130`. Each endpoint
carries its own `exit_code` in `--json`, which includes the gate's verdict.

**When the save is skipped.** An existing baseline file is never replaced by a run that did not
complete. `--save-baseline` writes nothing, and prints `Baseline not saved to FILE: ...` on stderr,
when the run was interrupted or when any endpoint failed (every request failed, or its own exit code
was `1`). A run that ends `2`, `3` or `4` (threshold breach, regression, failed export) is saved,
because its numbers are complete. The file is written like `--json` and a single run's baseline (a
plain open and write, so a symlink, `/dev/stdout` or a read-only directory behave the same); the text
is built first, so a value that cannot be serialised leaves an existing file as it was. A crashed worker that is hidden behind a threshold breach (`2`)
is detected too. A single run follows the same rule.

### Distributed Mode

Scale benchmarks across multiple machines by running one master and multiple workers:

```bash
# The same shared secret on the master and on every worker
export PYWRKR_WORKER_SECRET='<shared secret>'  # e.g. from: openssl rand -hex 32

# On the master node: coordinate 3 workers
pywrkr http://target:8080/ --master --expect-workers 3 -c 300 -d 60

# On each worker node: connect back to the master
pywrkr --worker master-host:9220
```

| Flag | Description |
|------|-------------|
| `--master` | Run as distributed master (coordinates workers) |
| `--worker HOST:PORT` | Run as distributed worker, connecting to master at HOST:PORT. A non-loopback master requires `--worker-secret` |
| `--worker-secret SECRET` | Shared secret authenticating the master/worker channel (HMAC-SHA256). Also read from `PYWRKR_WORKER_SECRET` |
| `--expect-workers` | Number of workers the master should wait for before starting |
| `--worker-wait-timeout SECONDS` | How long the master waits for all `--expect-workers` workers to connect and authenticate before giving up and exiting 1 (default: `300`). Also read from `PYWRKR_WORKER_WAIT_TIMEOUT` |
| `--bind` | Master bind address (default: `0.0.0.0`). Any non-loopback address requires `--worker-secret` |
| `--port` | Master listen port (default: `9220`) |
| `--allow-partial` | Accept a run in which some workers never reported (default: off — see below) |

The master splits the workload evenly across workers, collects results, and produces a single
aggregated report. `-n`, `--rate` and `--rate-ramp` describe the **cluster total**: `--expect-workers
3 -n 1000` runs 1,000 requests in total (334/333/333), and `--rate 100` drives 100 rps across the
cluster, not per node. The split is logged when the config goes out:

```
Master: splitting the load across 3 workers: -n 1,000 -> 334/333/333, --rate 100 -> 33.3333 rps each
```

`-c/--connections` is deliberately **per node** — it sizes that node's own pool rather than a share
of the work — and `-d` is the window every node runs for.

**A run missing workers exits 1.** A node that refuses the run, times out, or sends something
unusable is counted, not just logged: if fewer nodes report than `--expect-workers` asked for, the
run carried less load than you specified, so the master exits `1` rather than passing a gate on a
fraction of the intended traffic. `--allow-partial` accepts it instead. Either way the report
carries `workers_reported` and `workers_expected` tags, so a partial run stays identifiable in JSON
output and in whatever the metrics landed in — not only in the exit code.

**Set `--worker-secret` on any run that leaves localhost.** Without it the control channel is
unauthenticated: anything that can reach the master's port can register as a worker, receive the
run's credentials (`-A`, `-H`, cookies, body) and feed it forged results, and anything that can reach
a worker can hand it a config and make it generate traffic. A master therefore **refuses to start**
on a non-loopback `--bind` — including the default `0.0.0.0` — without a secret, and a worker
refuses to connect to a non-loopback master without one; for a local run use `--bind 127.0.0.1` and
`--worker 127.0.0.1:9220`. The master and every worker must use the same value, and passing it through the
environment keeps it out of the process table. The secret **authenticates** the two ends; it does not
**encrypt** anything. The channel is plain TCP, so the config (credentials included) and the results
still cross the network in clear text: run it on a trusted network, or tunnel it (SSH, WireGuard, a
service mesh). pywrkr has no TLS for this channel.

With a secret, the master and every worker must run the same pywrkr version. The handshake binds
each proof to a role and to both sides' nonces, and a peer that speaks the older handshake is
refused in both directions, with a message that says to upgrade it. The proof stops a listener that
does not know the secret from passing as the master, but it does not protect the connection after
the handshake: a peer that can reach the real master can still relay the handshake between it and a
worker, and then read or change the frames that follow. That is why the advice above to use a
trusted network or a tunnel stands.

```bash
export PYWRKR_WORKER_SECRET='<shared secret>'  # same value on master and every worker
pywrkr http://target:8080/ --master --expect-workers 3 -c 300 -d 60
pywrkr --worker master-host:9220
```

Whatever the secret, a worker checks the URLs in the config it receives: the target and any
`--otel-endpoint` / `--prom-remote-write` URL must be `http://` or `https://` (the rule the CLI
applies to its own URL), a scenario `ws:` step must be `ws(s)://` or `http(s)://`, and a traffic
profile may not name a file on the worker. A link-local or cloud-metadata host (such as
`169.254.169.254`) is allowed but logged as a warning.

**A worker's exit code means something.** `0` only when a benchmark ran and its results reached the
master. Every give-up path — the master unreachable, authentication refused, a config that never
arrived, a missing HTTP/2 backend, a master that vanished mid-run — exits `1`, and a run cut short by
Ctrl-C, SIGTERM or the master's stop request exits `130` (see [Exit codes](#exit-codes)). Without
that, systemd, a Kubernetes Job or a Jenkins agent could not tell a completed run from a five-minute
wait for a master that never appeared.

**Interrupts.**

- **Ctrl-C or SIGTERM on the master** during the run sends every worker a `stop` message. Each
  worker ends its load, sends what it measured and exits `130`. The master waits up to 10 seconds
  for them (it stops waiting as soon as every worker has answered), merges the results, marks the
  report `interrupted` and exits `130`. A worker that does not answer in time is dropped with a
  warning, and may still be sending load. A second Ctrl-C exits the master at once, with no report;
  the workers then see the closed connection and stop. Interrupting a master that is still waiting
  for workers closes their connections and sends nothing: those workers exit `1`.
- **Ctrl-C or SIGTERM on a worker** ends that worker's run. It sends its partial result with
  `"interrupted": true` and exits `130`. The master does not stop the other workers: it waits for
  them, then reports the merged run as `interrupted` and exits `130`. The rate is the total
  requests over the longest worker duration.
- **A lost master.** A worker whose connection to the master drops mid-run (the master was killed,
  or the network reset) stops its load at once and exits `1`: it cannot deliver a result, and a run
  nobody controls must not keep loading the target. A master that vanishes without closing the
  connection is not noticed until the worker next sends.
- **Upgrading.** Upgrade workers first. A new worker stops when an old master dies, and exits `130`
  on its own signal, but an old master ignores the `interrupted` field and still exits `0`. An old
  worker ignores `stop`: a new master waits the 10 seconds, warns, and exits `130`, and that worker
  runs on to the end of its own duration.

**Throughput timeline across nodes.** Each node counts completed requests per second from its own
run start and sends the list as `rps_per_second`; the master sums the lists by index. Node skew is
therefore the start-command skew, typically under a second. If any node does not send the field (an
older pywrkr), the master leaves `rps_per_second` empty and the timelines bucket `rps_timeline`
for that run.

### TLS / SSL Verification

By default, SSL certificate verification is **disabled** to allow benchmarking dev/staging servers with self-signed certs. Enable it for production targets and supply a custom CA bundle when needed:

```bash
# Enable standard TLS verification
pywrkr https://example.com --ssl-verify -c 50 -d 30

# Benchmark an internal HTTPS service with a corporate CA
pywrkr https://internal.corp.example.com/api/health \
  --ssl-verify \
  --ca-bundle /etc/ssl/certs/corporate-ca.pem \
  --duration 60
```

The same options are available via environment variables: `PYWRKR_SSL_VERIFY=true`, `PYWRKR_CA_BUNDLE=/path/to/ca.pem` and `PYWRKR_ALLOW_INSECURE_CREDENTIALS=1`.

**Credentials are never sent over unverified TLS by accident.** Verification stays off by default, but a run that would send Basic auth (`-A`), cookies (`-C`), a credential header (a name containing `auth`, `token`, `api-key`, `secret` or `cookie`, on the command line or in a scenario step) or URL userinfo to an `https://` or `wss://` target without verification is refused: pywrkr prints an error and exits 64 before any request. Fix it with `--ssl-verify` (or `PYWRKR_SSL_VERIFY=1`), optionally with `--ca-bundle FILE` for a private CA. For a lab target you trust, opt out with `--allow-insecure-credentials` or `PYWRKR_ALLOW_INSECURE_CREDENTIALS=1`; a WARNING is then printed. The check is name-based: it looks at header names, cookies, `-A` and URL userinfo, and does not inspect request bodies. A scenario step whose `path` or `ws` starts with a template (`${...}`) may turn out to be TLS, so it counts as TLS when credentials are in use. A bare `--ca-bundle` (or `PYWRKR_CA_BUNDLE`) turns verification on; `PYWRKR_CA_BUNDLE` together with `PYWRKR_SSL_VERIFY=0` is a contradiction and exits 64, while `--ca-bundle` on the command line wins over `PYWRKR_SSL_VERIFY=0`. In a distributed run the master makes the check, workers use the master's setting, and a worker frame without `verify` means on.

A bad bundle is reported before the run starts when verification is on and a target or scenario step is `https://` or `wss://`. A step whose scheme comes from a template (`${d.url}`) is not seen, so it is checked only when it runs.

## Installation

```bash
# Basic (aiohttp only)
pip install pywrkr

# With live TUI dashboard
pip install pywrkr[tui]

# With OpenTelemetry export
pip install pywrkr[otel]

# With the HTTP/2 backend (--http2)
pip install pywrkr[http2]

# With the pytest plugin dependency
pip install pywrkr[pytest]

# Everything
pip install pywrkr[all]
```

## Development Setup

```bash
# Install in editable mode with dev + lint dependencies
pip install -e ".[dev,lint]"
```

## Testing

```bash
# Run all tests
python -m pytest tests/ -v

# Run a specific test file
python -m pytest tests/test_pywrkr.py -v
python -m pytest tests/test_har_import.py -v

# Run a specific test class
python -m pytest tests/test_pywrkr.py::TestMakeUrl -v

# Run tests sequentially (useful for debugging)
python -m pytest tests/ -v -n 0
```

The test suite includes unit and integration tests covering:
- Formatting helpers, percentiles, histogram, timeline, CSV/JSON/HTML output
- Integration tests with a real aiohttp test server (duration mode, request-count mode, POST, auth, cookies, content-length verification, keepalive, cache-buster)
- User simulation integration tests (think time, ramp-up, jitter, error handling, output formats)
- Autofind integration tests (healthy server, error endpoint, threshold enforcement, binary search, JSON output, summary table)
- HAR import tests (parsing, filtering, scenario generation)
- Reporting module tests (formatting, percentile computation, threshold evaluation, CSV/JSON output)
- Multi-URL mode tests (URL file loading, entry parsing)
- Distributed mode tests (config/stats serialization, merge operations, TCP protocol)
- Worker utility tests (URL construction, headers, stats merging, breakdown aggregation)
- Scenario tests (extraction/correlation, step assertions, feeders, template functions, per-VU cookie jars)
- Baseline comparison, `summary`, GitHub Action and pytest-plugin tests
- HTTP/2 backend, WebSocket mode, streaming export and OpenAPI import tests

## Contributing

Contributions are welcome! Please read the [Contributing Guide](CONTRIBUTING.md) for details on how to get started, report bugs, suggest features, and submit pull requests.

This project follows the [Contributor Covenant Code of Conduct](CODE_OF_CONDUCT.md). By participating, you are expected to uphold this code.

## License

MIT
