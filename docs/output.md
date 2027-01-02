# Output formats

This page describes what a pywrkr run prints and which files it can write. It includes the key
reference for the `--json` files.

For metric exports to OpenTelemetry and Prometheus, see [observability.md](observability.md).

## Overview

| Option | Result |
|--------|--------|
| (none) | Progress line, then a text report on stdout |
| `--live` | A live dashboard instead of the progress line |
| `-v`, `--verbosity N` | Log level 0 to 4, on stderr |
| `--json FILE` | Results as JSON |
| `-e`, `--csv FILE` | Percentile table as CSV |
| `-w`, `--html` | A plain HTML table, printed to stdout after the text report |
| `--html-report FILE` | A self-contained HTML report with charts |
| `--latency-breakdown` | Adds per-phase timings to the report and the files |

Rules for output files:

- The parent directory of `--json`, `--csv` and `--html-report` must exist. Otherwise pywrkr exits
  with code 64 before it sends a request.
- `--json`, `--csv`, `--html-report`, `--save-baseline` and `--baseline` must name different files,
  including the numbered names that `--url-file` gives the reports of each endpoint. Otherwise
  pywrkr exits with code 64 before it sends a request. See
  [Keeping a baseline up to date](ci.md#keeping-a-baseline-up-to-date).
- A write that fails after the run prints `Error: cannot write ...` on stderr. The other files are
  still written and the run exits with code 1 or a stronger one. See
  [Exit codes](cli-reference.md#exit-codes).
- With `--autofind`, only `--json` is available. `--html-report`, `--csv` and `-w` are refused.
- In a distributed run, the master writes the files from the merged results. See
  [distributed.md](distributed.md).

## Terminal report

```bash
pywrkr http://localhost:8080/items -c 5 -d 2
```

```text
======================================================================
  BENCHMARK RESULTS
======================================================================

  Target:            http://localhost:8080/items
  Mode:              2.0s duration
  Duration:          2.02s
  Connections:       5
  Keep-Alive:        yes
  Total Requests:    889
  Total Errors:      0
  HTTP Versions:     1.1: 889
  Success Rate:      100.00% (889/889)
  Requests/sec:      440.96
  Transfer/sec:      116.27KB/s
  Total Transfer:    234.40KB

======================================================================
  LATENCY STATISTICS
======================================================================
    Min:             2.47ms
    Max:            21.44ms
    Mean:           11.28ms
    Median:         10.97ms
    Stdev:           5.33ms

  Latency Percentiles:
    p50          10.97ms
    p75          15.92ms
    p90          18.66ms
    p95          19.67ms
    p99          20.48ms
```

The report has these sections. A section appears only when it has data.

| Section | Contents |
|---------|----------|
| Benchmark results | Target, mode, counts, rates and transfer |
| WebSocket statistics | `ws://` and `wss://` runs only. See [protocols.md](protocols.md) |
| Latency statistics | Min, max, mean, median, stdev, percentiles, "served within" table, histogram |
| Latency breakdown | With `--latency-breakdown` |
| Negotiated protocol | With `--http2`, or when more than one HTTP version was seen |
| Status code distribution | Count of each status code, and its share of all requests (of all handshakes in a WebSocket run) |
| Error distribution | Count of each [error key](#error-keys) |
| Per-step breakdown | Scenario runs. See [scenarios.md](scenarios.md) |
| Throughput timeline | Requests per second, in buckets of 1/20 of the run, at least 1 second |
| SLO threshold results | With `--threshold`. Printed last |

Details:

- Percentiles use the nearest-rank method. The median is the p50.
- p99.9 appears only with at least 1,000 latency samples. p99.99 needs 10,000.
- Min, max, mean, stdev and the connection counts cover every request. In a long run the percentiles
  are estimates from a random sample: up to 100,000 latencies for the run, and 10,000 to 80,000 for
  each scenario step. The histogram is then scaled to all requests, and its heading says so.
- Latency samples include failed requests: HTTP errors and transport errors such as a refused
  connection.
- `Requests/sec` counts every request, failed ones included.
- A user simulation (`-u`) also prints `Virtual Users`, `Ramp-up`, `Think Time`, `Avg Reqs/User`
  and `Sessions`.
- `Interrupted: yes` marks a run that Ctrl-C or SIGTERM cut short.
- Text that comes from the server or from a scenario is escaped before it is printed.

With `--rate`, the report adds the target and the achieved rate. A shortfall of more than 10% (or
below a stricter `--fail-on-rate`) adds a warning:

```text
  Requests/sec:      161.75
  Target RPS:        2,000.00
  Actual RPS:        163.00
  Rate Limit Waits:  0
  Transfer/sec:      42.65KB/s
  Total Transfer:    85.96KB
  WARNING: achieved 163.00 rps of the 2,000.00 target (92% of the requested load was not sent). Raise --connections (or lower --rate) if the target matters.
```

See [load-modes.md](load-modes.md) for how the achieved rate is measured.

## Progress line and live dashboard

While a run is in progress, pywrkr rewrites one line on stdout once a second:

```text
  [ 50.0%]      169 requests |    168.9 req/s | 0 errors
```

A `-n` run shows `done/total` requests. A `-u` run also shows the number of active users. The line
is written even when stdout is redirected. WebSocket runs have no progress line.

`--live` replaces it with a terminal dashboard that refreshes every 0.5 seconds. It needs the
`tui` extra (`pip install "pywrkr[tui]"`). Without it pywrkr exits with code 64. Its percentiles are
estimates from a random sample of at most about 5,000 latencies; the report at the end uses all
samples that pywrkr holds.

```bash
pywrkr http://localhost:8080/ -c 4 -d 2 --live
```

```text
╭─────────────────────────── pywrkr Live Dashboard ────────────────────────────╮
│ Target:           http://localhost:8080/                                     │
│ Mode:             2.0s duration                                              │
│                   Elapsed: 1.6s / 2.0s  [███████████████░░░░░] 78.0%         │
│                                                                              │
│ Requests:         501                                                        │
│ Errors:           0 (0.0%)                                                   │
│ RPS:              321.0                                                      │
│ Transfer:         84.64KB/s                                                  │
│                                                                              │
│ Latency           p50: 11.95ms  p95: 20.13ms  p99: 21.06ms                   │
│                                                                              │
│ Status Codes:     200: 501                                                   │
│ Throughput:       ████████████████████████ 321 req/s                         │
╰──────────────────────────────────────────────────────────────────────────────╯
```

`--live` is rejected for `ws://` targets, with `--autofind` and with `--master`. To follow a
distributed run, use [`--export-interval`](observability.md#live-streaming-with---export-interval).

## Verbosity

`-v N` sets how much pywrkr logs to stderr. `N` is 0 to 4. Other values exit with code 64.

| Level | Logged |
|-------|--------|
| 0 (default), 1 | Warnings that are always on, such as one line per transport error |
| 2 | Also one line per failed assertion |
| 3 | Also the status code of every response (`[v3]`) |
| 4 | Also method, URL, status, size and latency of every response (`[v4]`) |

```text
DEBUG [pywrkr.requests] [v4] GET http://localhost:8080/mixed -> 404 (1B, 583.33us)
```

Levels 3 and 4 log one line per request, so use them for short debug runs. They also make pywrkr
read response bodies even with `--no-read-body`. The query string of a logged URL is redacted.

## Transfer counts and compressed responses

`Total Transfer`, `Transfer/sec`, `total_bytes` and `transfer_per_sec_bytes` count the **decoded
response body**. Headers are not counted. pywrkr decompresses a `gzip` or `br` body before it
counts it. Against a server that compresses, these numbers are therefore larger than the network
traffic. The `total_bytes` and `transfer_rate` metrics of `--threshold` and `--fail-on` use the
same counts.

When responses are compressed, the report says so:

```text
  Total Transfer:    488.28KB
  Body Encoding:     gzip: 100 (transfer counts the decoded body)
  Wire Body:         4.00KB (100 responses, headers excluded)
```

- `Wire Body` (`total_wire_bytes`) is the sum of the `Content-Length` headers. It is the size of
  the compressed bodies, without headers, framing or TLS.
- A chunked response has no `Content-Length`. `wire_bytes_responses` says how many responses the
  sum covers. When none has a length, the report prints `not measurable`.
- `content_encodings` counts responses per encoding. `identity` counts as no encoding.
- A value that is not one to four plain tokens (such as `gzip` or `gzip, br`) is counted as
  `other`. At most 32 distinct values are kept.
- HEAD, 1xx, 204 and 304 responses add to neither the encodings nor the wire bytes.
- With `--no-read-body` the report prints `(bodies not read)`.
- A distributed worker that does not report encodings is shown as `unknown`
  (`encoding_unknown_responses`).

To measure wire bytes, ask the server not to compress: `-H "Accept-Encoding: identity"`.

## JSON output

```bash
pywrkr http://localhost:8080/items -c 5 -d 2 --json results.json
```

```json
{
  "schema_version": 1,
  "pywrkr_version": "8.0.2",
  "duration_sec": 2.016,
  "connections": 5,
  "total_requests": 889,
  "total_errors": 0,
  "successful_requests": 889,
  "requests_per_sec": 440.96,
  "successful_requests_per_sec": 440.96,
  "transfer_per_sec_bytes": 119058.57,
  "total_bytes": 240030,
  "content_encodings": {},
  "total_wire_bytes": 240030,
  "wire_bytes_responses": 889,
  "encoding_unknown_responses": 0,
  "content_length_errors": 0,
  "redirect_headers_withheld": 0,
  "extract_failures": 0,
  "template_errors": 0,
  "crashed_workers": 0,
  "status_codes": { "200": 889 },
  "http_versions": { "1.1": 889 },
  "error_types": {},
  "rps_timeline": [[0.0, 86], [1.019, 85], [0.0, 85]],
  "rps_per_second": [436, 453],
  "export_errors": [],
  "interrupted": false,
  "started_at": "2026-12-22T11:33:38+00:00",
  "config": {
    "mode": "duration",
    "connections": 5,
    "users": null,
    "duration": 2.0,
    "fail_on_rate": null,
    "num_requests": null,
    "rate": null,
    "rate_ramp": null,
    "traffic_profile": null,
    "ramp_up": null,
    "think_time": null,
    "think_time_jitter": null,
    "message_interval": null,
    "http2": false,
    "url_host": "localhost:8080",
    "url": "http://localhost:8080/items",
    "keep_alive": true,
    "threads": 4,
    "timeout_sec": 30.0,
    "read_body": true,
    "max_response_bytes": 16777216
  },
  "latency": {
    "min": 0.002473,
    "max": 0.021444,
    "mean": 0.011283,
    "median": 0.010975,
    "stdev": 0.005334
  },
  "percentiles": {
    "p50": 0.010975,
    "p75": 0.015919,
    "p90": 0.018662,
    "p95": 0.019665,
    "p99": 0.020479
  }
}
```

(`rps_timeline` is shortened here.) All times are in seconds and all sizes in bytes.
Rates, latencies and percentiles have full precision, so the numbers can be longer than shown here.

### Keys that are always present

These keys are in every single-run file and in every `--url-file` endpoint entry.

| Key | Type | Meaning |
|-----|------|---------|
| `schema_version` | int | Format version, `1` |
| `pywrkr_version` | string | Version that wrote the file |
| `duration_sec` | number | Measured duration of the run |
| `connections` | int | Connections, or virtual users with `-u`. In a distributed run, the sum over the workers that reported |
| `total_requests` | int | Requests made, failed ones included |
| `total_errors` | int | Failed requests |
| `successful_requests` | int | `total_requests - total_errors`, never below 0 |
| `requests_per_sec` | number | All requests per second |
| `successful_requests_per_sec` | number | Successful requests per second |
| `total_bytes` | int | [Decoded body bytes](#transfer-counts-and-compressed-responses) |
| `transfer_per_sec_bytes` | number | `total_bytes` per second |
| `content_encodings` | object | Encoding to response count; `{}` if none |
| `total_wire_bytes` | int | Sum of declared `Content-Length` values |
| `wire_bytes_responses` | int | Responses that the sum covers |
| `encoding_unknown_responses` | int | Responses from a worker that does not report encodings |
| `content_length_errors` | int | `-l` / `--verify-length` mismatches. Not part of `total_errors` |
| `redirect_headers_withheld` | int | Redirects to another origin followed without your headers |
| `extract_failures` | int | Scenario `extract` rules that found no value |
| `template_errors` | int | Scenario steps that could not be rendered |
| `crashed_workers` | int | Connections or users that stopped on an unexpected exception. Their remaining load was not sent. Above 0 the run exits 1 or stronger |
| `status_codes` | object | Status code (string) to count. `"0"` means a status that is not three digits |
| `http_versions` | object | Negotiated version to count |
| `error_types` | object | [Error key](#error-keys) to count |
| `rps_per_second` | list of int | [Requests per whole second](#throughput-series) |
| `rps_timeline` | list | [Per-connection intervals](#throughput-series) |
| `export_errors` | list | [Failed metric exports](observability.md#failures-and-exit-code-4); `[]` if none |
| `interrupted` | bool | `true` when SIGINT or SIGTERM cut the run short. Reaching `-d` is not an interrupt |

### Optional keys

| Key | Present when |
|-----|--------------|
| `started_at` | The run start is known (every run from the command line). ISO-8601 with UTC offset |
| `config` | Every run from the command line |
| `tags` | At least one `--tag`. A distributed master adds `workers_expected` and `workers_reported` |
| `latency` | At least one latency sample: `min`, `max`, `mean`, `median`, `stdev` |
| `percentiles` | With `latency`: `p50`, `p75`, `p90`, `p95`, `p99`; `p99.9` from 1,000 samples; `p99.99` from 10,000 |
| `thresholds` | `--threshold` is used. See [Threshold verdicts](#threshold-verdicts) |
| `step_stats` | Scenario runs |
| `websocket` | `ws://` and `wss://` runs |
| `latency_breakdown` | `--latency-breakdown` |
| `target_rps` | `--rate` |
| `ramp_target_rps` | `--rate` with `--rate-ramp` |
| `traffic_profile` | `--rate` with `--traffic-profile` |
| `rate_limit_waits` | `--rate`, except in distributed runs |
| `rate_achieved`, `rate_shortfall_pct`, `rate_verdict` | `--rate` and the run was not interrupted and has a send window |

A single-run file has no top-level `exit_code`. Use the exit code of the process.

### The `config` block

`config` records the load shape, so that `pywrkr compare` can tell whether two runs are
comparable.

| Key | Meaning |
|-----|---------|
| `mode` | `duration`, `requests` or `users`; prefixed `scenario:` for scenario runs |
| `connections`, `users`, `duration`, `num_requests`, `rate`, `fail_on_rate` | The values asked for; `null` when not used |
| `rate_ramp`, `traffic_profile` | `--rate-ramp` and the description of `--traffic-profile`; `null` when not used |
| `ramp_up` | `--ramp-up`. `null` without `-u` |
| `think_time`, `think_time_jitter` | The mean pause in seconds (a scenario's own `think_time` wins) and `--think-jitter`. `null` for a run without `-u` and without a scenario |
| `message_interval` | Seconds between the messages of a WebSocket run. `null` for other runs, and without a message |
| `http2` | Whether `--http2` was given |
| `pool_size` | `-c` of a `-u` run, where `connections` is the number of users. In a distributed run, the sum over the workers that reported. Only with `-u` |
| `url_host` | `host[:port]` of the target |
| `url` | The target, [redacted](#redaction-of-urls) |
| `keep_alive` | Whether keep-alive was on |
| `threads` | `-t` as given; it has no effect on the load. `null` with `-u` and for WebSocket runs |
| `timeout_sec` | Request timeout |
| `read_body` | `false` with `--no-read-body` |
| `max_response_bytes` | Limit in bytes per decoded HTTP response body. `null` for WebSocket runs |

### Nested blocks

`step_stats` maps each step name to:

| Key | Meaning |
|-----|---------|
| `count`, `errors` | Attempts and failed attempts |
| `requests_per_sec`, `error_rate` | Attempts per second; errors as a percent of attempts |
| `min`, `max`, `mean`, `median`, `stdev` | Latency in seconds. Absent if the step has no sample; `stdev` needs two |
| `p50` ... `p99.99` | Same rules as `percentiles` |

`latency_breakdown` has `dns`, `connect`, `tls`, `ttfb`, `transfer` and `total`. Each has `avg`,
`min`, `max`, `p50`, `p95` and `count`. It also has `new_connections` and `reused_connections`.
Above 100,000 requests `avg`, `p50` and `p95` are estimates from a sample; the other values still
cover every request. Phases and counts that the backend cannot observe are left out: with `--http2`,
only `ttfb`, `transfer` and `total` remain. A `dns` or `tls` block of zeros means that no request
measured that phase; the terminal shows `n/a` for it. See [protocols.md](protocols.md).

`rate_verdict` has `window_sec`, `target_rps`, `achieved_rps`, `shortfall_pct`, `tolerance_pct`,
`passed`, `fail_on_rate` and `floor_failed`.

`websocket` has:

| Key | Contents |
|-----|----------|
| `latency_metric` | `rtt` or `handshake`: what `latency` and `percentiles` describe |
| `primary_metric` | `messages` or `connections`: what `total_requests` counts |
| `connections` | `opened`, `failed`, `dropped`, `unfinished` (handshakes without an answer when the run ended), `reconnects`, `peak_concurrent` |
| `messages` | `sent`, `received`, `sent_per_sec`, `received_per_sec`, `bytes_sent`, `bytes_received`, `reply_timeouts`, `unexpected_replies` |
| `handshake`, `rtt` | `count`, `min`, `max`, `mean`, `percentiles`; `{}` when nothing was measured |
| `close` | `frames_sent`, `unacknowledged`, `codes` (close code to count) |

In a scenario run with `ws:` steps, `latency_metric` can be `step`.

### Threshold verdicts

`thresholds` has one entry per `--threshold`:

```json
[{ "expression": "error_rate < 1%", "metric": "error_rate", "operator": "<",
   "value": 1.0, "actual": 35.0, "passed": false }]
```

- A per-step threshold also has `step`.
- Values are in base units (seconds, percent).
- `actual` is `null` and `passed` is `false` when the run could not measure the metric.
- The verdicts are the ones that set the exit code.
- A file written by `--save-baseline` in a single run has no `thresholds`. All other keys are the
  same as in the `--json` file, including failed exports in `export_errors`. A `--url-file`
  baseline is the same document as `--json`, so it has them.

See [ci.md](ci.md) for the threshold syntax.

### `--url-file` files

A `--url-file` run writes one document:

| Key | Meaning |
|-----|---------|
| `schema_version` | `1` |
| `mode` | `"multi_url"` |
| `interrupted` | `true` when the run was cut short |
| `endpoint_count` | Number of endpoints that ran |
| `total_requests`, `total_errors` | Sums over all endpoints |
| `export_errors` | All endpoints' failed exports, each with its endpoint `index` |
| `exit_code` | Combined exit code of the endpoints |
| `thresholds_failed_endpoints` | With `--threshold`: `index` of each endpoint that breached, `[]` if none |
| `config` | The shared `config` block, without `url` and `url_host` |
| `endpoints` | One entry per endpoint |

Each entry has the full single-run shape, with its own `config`, plus `index` (from 1), `url`,
`method` and `exit_code`. `interrupted` is `true` only on the endpoint that was in flight.

### `--autofind` files

An `--autofind` file holds a load ramp, not the metrics of one run.

| Key | Meaning |
|-----|---------|
| `schema_version`, `pywrkr_version`, `started_at` | As above |
| `url` | Target, redacted |
| `tags` | Always present, `{}` if none |
| `config` | `mode` (`"autofind"`), `url`, `url_host`, `connections`, `threads` (`null`), `keep_alive`, `timeout_sec`, `read_body`, `max_response_bytes`, `start_users`, `max_users`, `step_multiplier`, `step_duration`, `max_error_rate`, `max_p95` |
| `max_error_rate`, `max_p95`, `step_duration` | Also at the top level |
| `max_sustainable_users` | The result; `null` if none was found or the ramp was interrupted |
| `limit_found` | `true` when a step failed, so the ramp found where the target stops. `false` when none did, and `max_sustainable_users` is then only a lower bound. Also `false` after an interrupt. Missing in files from 6.0.0 and older |
| `interrupted` | `true` when the ramp was cut short |
| `steps` | One entry per step, in run order |
| `export_errors` | One entry per exporter, endpoint and phase, with `steps` (count) and `users` (list) |

A step entry has `users`, `rps`, `p50`, `p95`, `p99`, `error_rate`, `total_requests`,
`total_errors`, `passed`, `interrupted`, `measured`, `latency_samples`, `cut_off`, `stalled` and
`export_errors`. `measured` says whether the percentiles come from real samples.
The values are not rounded, and `rps` covers the measured time of the step, as in a `-u` run.

`cut_off` is the number of requests that got no answer before the step ended. They are not in
`total_requests` or `total_errors`, but the time they waited is one of the `latency_samples`.
`stalled` is `true` when the target stopped answering, which fails the step. See
[The end of a step](load-modes.md#the-end-of-a-step). Files from 6.0.0 and older have neither key.

### Which files `compare` and `summary` accept

| File | `compare`, `--baseline` | `summary` | `summary --baseline` / `--fail-on` |
|------|-------------------------|-----------|-------------------------------------|
| Single run | Yes | Yes | Yes |
| `--url-file` | Only as the `--baseline` of another `--url-file` run | Yes, with a row per endpoint | No (exit 64) |
| `--autofind` | No (exit 64) | Yes, shows the ramp | No (exit 64) |

See [ci.md](ci.md) for the commands and their exit codes.

### Compatibility policy

- New keys are additive. `schema_version` changes only when a key is removed or renamed, or
  changes meaning.
- Readers must ignore keys that they do not know.
- A file written before a key existed does not have it. `compare` leaves such a metric out of its
  table, and a `--fail-on` rule on it fails with exit code 3.

## Error keys

`error_types` and the error distribution group failures under these keys.

| Key | Meaning |
|-----|---------|
| `HTTP 404`, `HTTP 503`, ... | Response with status 400 or higher that no `assert_status` expects |
| `HTTP 4xx (unregistered)`, `HTTP 5xx (unregistered)`, `HTTP other` | A status code that has no standard registration. `status_codes` keeps the number |
| Exception name, such as `ClientConnectorError` or `TimeoutError` | Transport error |
| `AssertStatus: ...`, `AssertMaxLatency: ...`, `AssertHeader: ...`, `AssertBody: ...`, `AssertBodyRegex: ...`, `AssertJson: ...` | Failed scenario assertion |
| `ExtractFailure: ...`, `TemplateError: ...`, `HeaderInjection: ...`, `StepPathError` | Scenario step that could not extract a value or could not be sent |
| `WSHandshake <status>`, `WSTimeout`, `WsExpect: ...` | Scenario `ws:` step |
| `ws_handshake_<status>`, `ws_handshake_timeout`, `ws_transport_error`, `ws_closed_by_peer` | `ws://` and `wss://` runs, and scenario `ws:` steps |
| `ws_reply_timeout`, `ws_send_<exception>` | `ws://` and `wss://` runs |
| `[other errors]` | Everything after the first 1,000 distinct keys |

One request that breaks several assertions adds one key per rule but counts as one error. The sum
of `error_types` can therefore be larger than `total_errors`.

## Throughput series

`rps_per_second` is the series to use. Index `i` holds the requests completed in second
`[i, i+1)` from the run start. Idle seconds are `0`.

- Its length is the configured `-d` rounded up. For a `-n` run or a run that stopped early it is
  the actual duration rounded up. The sum is `total_requests`.
- The last slot also holds requests that finished after the deadline, so it can be higher than
  the steady rate.
- WebSocket runs count messages sent, or connections opened.
- The terminal and HTML timelines are built from it.
- In a distributed run it is `[]` if a worker does not send it.

`rps_timeline` holds `[seconds_from_start, requests]` pairs, one per interval of each connection
or user. `-c 2` gives two entries per interval. An interval can be longer than one second. It is
not a per-second series. If a run has more than 100,000 entries, they are summed per second, or per
2, 4, 8, ... seconds, until they fit.

## Redaction of URLs

Reports, JSON files, HTML files and log lines show target URLs in a safe form:

- `user:password@` and `#fragments` are removed (a fragment shows as `#<redacted>`).
- Path parameters (`;...`) are redacted.
- Query values are always redacted: `?token=<redacted>`.
- A query parameter name is kept only when it looks like a short identifier. Otherwise, and for a
  bare part without `=`, it shows as `<redacted>`.
- At most 16 query parts are kept.

Secrets in the **path** (`/key/SECRET`) are not redacted. A secret used as a parameter name that
looks like an ordinary word can also appear. Put secrets in headers or in query values.
`--tag` values are not redacted. See [Credentials](cli-reference.md#credentials).

## CSV

```bash
pywrkr http://localhost:8080/ -c 50 -d 30 -e results.csv
```

The file has the header `Percentage,Time (ms)` and one row for each percentile from 1 to 100.

```text
Percentage,Time (ms)
1,2.52
2,2.712
3,2.813
```

A run with no latency sample writes no file. With `--url-file` and two or more endpoints, each
endpoint writes its own file: `results-1.csv`, `results-2.csv`, and so on.

## HTML table (`-w`)

```bash
pywrkr http://localhost:8080/ -c 50 -d 30 -w
```

`-w` prints a two-column table of metric names and values after the text report. It goes to
stdout, so redirecting stdout saves the text report and the table together. The table does not
include `config`, `tags` or `started_at`.

## HTML report (`--html-report`)

```bash
pywrkr http://localhost:8080/ -c 50 -d 30 --html-report report.html
```

The report is one HTML file with inline SVG charts. It uses no script and no external asset, so
it opens offline and from a CI artifact. Hover over a bar, point or slice to see its value.
A bar of the response time distribution shows the range of latencies that it covers.

The percentile chart includes `p99.99` from 10,000 latency samples. If an older report cuts off
the last digit, generate a new report with pywrkr 8.0.2 or later. Saved HTML files are static.

It contains:

- Banners for an interrupted run, a run where every request failed, and failed metric exports.
- Summary cards: requests, duration, requests per second, errors, mean, p95 and p99 latency, and
  transfer rate. The p95 card is highlighted above 1 second and the p99 card above 2 seconds.
- Run details: version, mode, load shape, success rate, latency statistics, HTTP versions,
  encodings, rate figures and tags.
- SLO thresholds, when `--threshold` is used.
- Charts: response time distribution, percentiles, requests per second over time, status codes,
  and the latency breakdown with its table. The grey "no response" part of the status code chart
  is the requests that got no complete response, such as refused connections and timeouts.
- Per-step, WebSocket and error tables, when they apply.

If every request failed, the latency cards show `n/a` and the latency charts are empty.
The mean, p95 and p99 cards also show `n/a` when no latency was measured.
A measured zero still appears as `0.00us`.

With `--url-file` and two or more endpoints, each endpoint writes `report-1.html`,
`report-2.html`, and so on.
