# pywrkr Examples

Sample benchmark outputs for the commands below. These demonstrate all major output formats and modes.

The outputs of sections 1-6 are produced by `examples/regenerate.py`, which runs those commands
against a local test server (`http://127.0.0.1:8080/`, a small page after 5-30 ms) instead of
`https://example.com/`, so the numbers describe a loopback server. Re-run it from the repository
root after changing the terminal report or the JSON results:

```bash
uv run python examples/regenerate.py
```

`tests/test_examples.py` fails when the JSON keys or the report's sections no longer match these files.

**Where the run configuration is reported.** The terminal output no longer opens with a preamble
(`Running benchmark`, `Method`, `Timeout`, `Rate Limit`): it was logged at INFO, and the CLI logs at
WARNING. The results still show the mode, connections or users, keep-alive and, for a rate-limited
run, the target RPS; the method and timeout are not printed. The JSON output's `config` object
records the run's settings (`mode`, `connections`, `users`, `duration`, `num_requests`, `rate`,
`url_host`, `url`, `keep_alive`, `threads`, `timeout_sec`, `read_body`), next to `schema_version`,
`pywrkr_version`, `started_at` and the per-response `http_versions`.

## Quick Reference

### 1. Basic Benchmark (JSON + CSV + HTML Report)

```bash
pywrkr -c 10 -d 5 \
    --json examples/basic-benchmark.json \
    -e examples/percentiles.csv \
    --html-report examples/report.html \
    https://example.com/
```

**Output files:**
- [`basic-benchmark-output.txt`](basic-benchmark-output.txt) — terminal output
- [`basic-benchmark.json`](basic-benchmark.json) — structured JSON results
- [`percentiles.csv`](percentiles.csv) — latency percentile table
- [`report.html`](report.html) — interactive Gatling-style HTML report (open in browser)

### 2. Rate-Limited Benchmark

Send requests at a controlled, constant rate:

```bash
pywrkr --rate 50 -d 5 \
    --json examples/rate-limited.json \
    https://example.com/
```

**Output files:**
- [`rate-limited-output.txt`](rate-limited-output.txt) — terminal output with Target RPS and Rate Limit Waits
- [`rate-limited.json`](rate-limited.json) — JSON results

### 3. Traffic Profile (Sine Wave)

Shape traffic as a sine wave oscillating between 20% and 100% of base rate:

```bash
pywrkr --rate 50 -d 5 \
    --traffic-profile "sine:cycles=2,min=0.2" \
    --json examples/traffic-profile-sine.json \
    https://example.com/
```

**Output files:**
- [`traffic-profile-sine-output.txt`](traffic-profile-sine-output.txt) — terminal output showing traffic profile info
- [`traffic-profile-sine.json`](traffic-profile-sine.json) — JSON results with `traffic_profile` field

### 4. User Simulation

Simulate 5 virtual users with think time and gradual ramp-up:

```bash
pywrkr -u 5 -d 5 \
    --think-time 0.5 --ramp-up 2 \
    --json examples/user-simulation.json \
    https://example.com/
```

**Output files:**
- [`user-simulation-output.txt`](user-simulation-output.txt) — terminal output with per-user stats
  and a `Sessions` line (each virtual user keeps its own cookie jar)
- [`user-simulation.json`](user-simulation.json) — JSON results

### 5. Latency Breakdown

See where each request spends its time (DNS, TCP, TLS, TTFB, transfer):

```bash
pywrkr -c 5 -d 5 \
    --latency-breakdown \
    --json examples/latency-breakdown.json \
    https://example.com/
```

**Output files:**
- [`latency-breakdown-output.txt`](latency-breakdown-output.txt) — terminal output with per-phase breakdown
- [`latency-breakdown.json`](latency-breakdown.json) — JSON results with `latency_breakdown` object

### 6. SLO Threshold Checks

Validate that latency and error rates meet your SLOs:

```bash
pywrkr -c 5 -d 5 \
    --threshold "p95 < 500ms" \
    --threshold "error_rate < 5%" \
    --json examples/threshold-check.json \
    https://example.com/
```

**Output files:**
- [`threshold-check-output.txt`](threshold-check-output.txt) — terminal output with PASS/FAIL results
- [`threshold-check.json`](threshold-check.json) — JSON results

Exit code is `0` if all thresholds pass and `2` if any breach. `64` means the command line itself is invalid (a bad flag or threshold expression, a missing file), so a CI script can tell "the target is too slow" from "fix the command".

### 7. HAR Import (Browser Recording)

Convert a browser-recorded HAR file into a pywrkr scenario or URL list:

```bash
# Convert HAR to scenario JSON (default: filters static assets, derives think times):
pywrkr har-import examples/sample-recording.har -o examples/har-import-scenario.json

# Convert HAR to URL file for --url-file mode:
pywrkr har-import examples/sample-recording.har --format url-file -o examples/har-import-urls.txt

# Include static assets and add status assertions. A scenario has one host, and the
# recording also has a file from cdn.example.com, so --domain is needed:
pywrkr har-import examples/sample-recording.har --include-static --domain api.example.com \
    --assert-status -o examples/har-import-scenario-with-assertions.json

# Then run the generated scenario:
pywrkr --scenario examples/har-import-scenario.json -u 50 -c 50 -d 30 https://api.example.com
```

**Input file:**
- [`sample-recording.har`](sample-recording.har) — sample HAR file with GET, POST, PUT, DELETE requests plus static assets

**Output files:**
- [`har-import-scenario.json`](har-import-scenario.json) — generated scenario (API requests only, with think times)
- [`har-import-urls.txt`](har-import-urls.txt) — generated URL file
- [`har-import-scenario-with-assertions.json`](har-import-scenario-with-assertions.json) — generated scenario with the static asset of the same host and status assertions

[`scenario-assertions.json`](scenario-assertions.json) is written by hand. It is the same flow with the
other [assertions](../docs/scenarios.md#assertions): body text and JSON, headers and latency.

### 8. Scripted Scenario with Correlation

Replay a multi-step authenticated flow: log in, capture the token / user id / session header, then
use them in later steps. Values extracted from one response become `${var}` in the next request's
path, headers, or body.

```bash
# Run the login flow with 100 virtual users for 60 seconds.
# --ssl-verify is required: the steps send credential headers to an https target.
pywrkr --scenario examples/scenario-correlation.json --ssl-verify -u 100 -c 100 -d 60

# The scenario carries its own base_url; override it with a positional URL:
pywrkr https://staging.example.com --scenario examples/scenario-correlation.json --ssl-verify -u 50 -c 50 -d 30
```

**Input file:**
- [`scenario-correlation.json`](scenario-correlation.json) — login → profile → form → save → logout,
  using all three extraction sources (`json`, `header`, `regex`)

Extraction failures and unresolved `${var}` references show up as `Extract Failures` /
`Template Errors` in the terminal summary, as `extract_failures` / `template_errors` in JSON output,
and as distinct `ExtractFailure: ...` / `TemplateError: ...` keys in the error distribution.

### 9. Cookie-Session Login (per-user sessions)

No token juggling required: the server sets a session cookie on login and each virtual user keeps
its own jar, so the rest of the flow is authenticated automatically. Only the CSRF token — which
lives in the HTML, not a cookie — needs extracting.

```bash
# 100 users each logging in as their own session
pywrkr --scenario examples/scenario-cookie-session.json -u 100 -c 100 -d 60

# Every iteration as a brand-new visitor: add "session": "fresh_per_iteration" to the file
# Ignore Set-Cookie entirely (e.g. benchmarking a CDN, where per-user cookies fragment the cache):
pywrkr --scenario examples/scenario-cookie-session.json -u 100 -c 100 -d 60 --no-session-cookies
```

**Input file:**
- [`scenario-cookie-session.json`](scenario-cookie-session.json) — CSRF extract → form login → two
  authenticated pages → logout

Static `-C` cookies are always sent on top of the jar, in every mode.

### 10. Data-Driven Scenario (CSV feeder + generators)

Log in as a different user on every iteration, driven by a CSV, with generated values for the
parts that should be unique per request:

```bash
# 5 users, each consuming one distinct CSV row (strategy: unique).
# The run ends after 5 iterations, when the rows are used up.
pywrkr --scenario examples/scenario-data-driven.json --ssl-verify -u 5 -d 30

# Replace the data set from the CLI and reuse the rows:
pywrkr --scenario examples/scenario-data-driven.json --ssl-verify \
    --data users=examples/users.csv --data-strategy users=loop -u 100 -c 100 -d 60
```

**Input files:**
- [`users.csv`](users.csv) — 5 credentials with `plan` and `region` columns
- [`scenario-data-driven.json`](scenario-data-driven.json) — login → search → create-order, using
  `${users.*}` columns plus `${uuid()}`, `${randstr()}`, `${randint()}`, `${counter(orders)}`, and
  `${now()}`

With `strategy: unique` each row is used at most once for the whole run and users stop once the
rows are spent, so the run size is bounded by the data. `loop` wraps around instead.

### 11. HTTP and WebSocket Scenario

[`scenario-websocket.json`](scenario-websocket.json) logs in over HTTP, subscribes over a WebSocket and
acknowledges over HTTP. It has no `base_url` and no `data` block, so pass the URL and the users file.
The WebSocket URL (`wss://ws.example.com/feed`) is fixed in the file.

```bash
pywrkr https://api.example.com --scenario examples/scenario-websocket.json \
    --data users=examples/users.csv --ssl-verify -u 5 -c 5 -d 60
```

### OpenAPI Import

```bash
pywrkr openapi-import examples/openapi-widget-api.json --method GET --method POST \
    --exclude flush --assert-status -o examples/openapi-import-scenario.json
```

[`openapi-import-scenario.json`](openapi-import-scenario.json) is generated from
[`openapi-widget-api.json`](openapi-widget-api.json). Read
[docs/importing.md](../docs/importing.md#before-you-run-the-scenario) before you run a generated file.

## Other Traffic Profiles

```bash
# Step function: discrete load levels
pywrkr --rate 100 -d 30 --traffic-profile "step:levels=20,50,100" https://example.com/

# Spike: periodic bursts at 5x baseline
pywrkr --rate 50 -d 30 --traffic-profile "spike:interval=10,multiplier=5" https://example.com/

# Square wave: alternating high/low
pywrkr --rate 50 -d 30 --traffic-profile "square:cycles=3,low=0.1" https://example.com/

# Sawtooth: repeated ramps
pywrkr --rate 50 -d 30 --traffic-profile "sawtooth:cycles=3" https://example.com/

# Business hours: 24h pattern compressed into test duration
pywrkr --rate 100 -d 60 --traffic-profile business-hours https://example.com/

# CSV replay: custom traffic curve from file
pywrkr --rate 100 -d 60 --traffic-profile "csv:traffic.csv" https://example.com/
```

## Sample CSV Traffic File

Create `traffic.csv` for CSV replay:

```csv
time_sec,rate
0,10
15,50
30,100
45,50
60,10
```

Or use multiplier mode:

```csv
time_sec,multiplier
0,0.1
15,0.5
30,1.0
45,0.5
60,0.1
```
