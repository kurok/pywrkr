# Metrics export

pywrkr can send its results to an OpenTelemetry collector and to a Prometheus Pushgateway, at the
end of a run or while it is in progress. This page lists the options, the exact metrics, and what
happens when an export fails.

For terminal, JSON, CSV and HTML output, see [output.md](output.md).

## Options

| Option | Meaning |
|--------|---------|
| `--otel-endpoint URL` | Export to an OTLP/HTTP collector. Needs `pip install "pywrkr[otel]"` |
| `--prom-remote-write URL` | Push to a Prometheus Pushgateway |
| `--export-interval SECONDS` | Also send snapshots during the run. At least 1 |
| `--tag key=value` | Label every exported metric. Repeatable |

Both exporters can be used together.

Startup checks (exit code 64):

- `--otel-endpoint` without the OpenTelemetry packages.
- An endpoint whose scheme is not `http` or `https`, that has no host or an invalid port, or that
  holds whitespace.
- `--export-interval` without an export endpoint, or below 1.
- A `--tag` without `=`.

## OpenTelemetry

```bash
pip install "pywrkr[otel]"
pywrkr http://localhost:8080/ -c 100 -d 30 \
    --otel-endpoint http://localhost:4318 --tag environment=staging
```

Give the collector's base URL or the full metrics endpoint. pywrkr adds `/v1/metrics` when the URL
has no path. A URL with a path is used as given.

### Metrics

| OTel name | OTLP type | Unit of the value |
|-----------|-----------|-------------------|
| `pywrkr.requests.total` | Sum, monotonic, cumulative | requests |
| `pywrkr.errors.total` | Sum, monotonic, cumulative | failed requests |
| `pywrkr.requests_per_sec` | Sum, non-monotonic (up-down counter) | requests per second |
| `pywrkr.transfer_bytes_per_sec` | Sum, non-monotonic | decoded body bytes per second |
| `pywrkr.duration_sec` | Sum, non-monotonic | seconds |
| `pywrkr.latency.p50` | Sum, non-monotonic | milliseconds |
| `pywrkr.latency.p95` | Sum, non-monotonic | milliseconds |
| `pywrkr.latency.p99` | Sum, non-monotonic | milliseconds |
| `pywrkr.latency.mean` | Sum, non-monotonic | milliseconds |
| `pywrkr.latency.max` | Sum, non-monotonic | milliseconds |
| `pywrkr.active_users` | Sum, non-monotonic | virtual users running now. Snapshots only |
| `pywrkr.target_rate` | Sum, non-monotonic | requests per second that `--rate` aims for now. Snapshots only |

- No OTLP unit field is set.
- The values that look like gauges are up-down counters. A backend shows them as
  non-monotonic sums. Read the last value; do not apply a rate to them.
- Latency metrics are left out when there is no latency sample.
- Attributes on each data point are the tags.
- The resource has `service.name` = `pywrkr`, the tags, and the attributes that the SDK adds.
  A `service.name` tag replaces the default.
- The instrumentation scope is `pywrkr`.
- Each push uses a new meter provider, so the start time of the series changes on every push.
- A push normally reaches the collector twice with the same values (a flush, then a shutdown).
- When no connection to the collector can be opened, a push gives up after about 3 seconds. A
  collector that accepts the connection but does not answer holds it for up to 10 seconds, or for
  `OTEL_EXPORTER_OTLP_TIMEOUT`. The run waits for its last pushes before it ends.

The exporter reads the standard `OTEL_EXPORTER_OTLP_*` environment variables, for example
`OTEL_EXPORTER_OTLP_HEADERS` for an API key.

## Prometheus Pushgateway

```bash
pywrkr http://localhost:8080/ -c 100 -d 30 \
    --prom-remote-write http://pushgateway:9091 --tag environment=staging
```

Despite the option name, this is **not** the Prometheus remote-write protocol. pywrkr sends an
HTTP `POST` in the text exposition format to `<URL>/metrics/job/pywrkr`. It needs no extra
packages. The request times out after 10 seconds.

The path is added to the path of the URL. A query string in the URL is kept.

```text
# HELP pywrkr_requests_total Total requests
# TYPE pywrkr_requests_total counter
pywrkr_requests_total{env="staging"} 100
# HELP pywrkr_errors_total Total errors
# TYPE pywrkr_errors_total counter
pywrkr_errors_total{env="staging"} 0
# HELP pywrkr_requests_per_sec Requests per second
# TYPE pywrkr_requests_per_sec gauge
pywrkr_requests_per_sec{env="staging"} 183.87
```

(Trimmed.)

### Metrics

| Name | Type | Unit |
|------|------|------|
| `pywrkr_requests_total` | counter | requests |
| `pywrkr_errors_total` | counter | failed requests |
| `pywrkr_requests_per_sec` | gauge | requests per second |
| `pywrkr_transfer_bytes_per_sec` | gauge | decoded body bytes per second |
| `pywrkr_duration_sec` | gauge | seconds |
| `pywrkr_latency_p50_ms` | gauge | milliseconds |
| `pywrkr_latency_p95_ms` | gauge | milliseconds |
| `pywrkr_latency_p99_ms` | gauge | milliseconds |
| `pywrkr_latency_mean_ms` | gauge | milliseconds |
| `pywrkr_latency_max_ms` | gauge | milliseconds |
| `pywrkr_active_users` | gauge | virtual users running now. Snapshots only |
| `pywrkr_target_rate` | gauge | requests per second that `--rate` aims for now. Snapshots only |

- Labels are the tags. A tag whose name is not a valid label name
  (`[a-zA-Z_][a-zA-Z0-9_]*`) is left out. For example `build-id` is dropped; use `build_id`.
  The OTel export and the JSON file keep it.
- Latency metrics are left out when there is no latency sample.
- The counters hold the totals of one run. Each run starts again from zero.

### All pushes share one group

Every push goes to the group `job="pywrkr"`. A Pushgateway `POST` replaces the metrics of the same
name in the group, whatever their labels are. So the Pushgateway holds only the last push:

- The end-of-run push replaces the streamed snapshots. It has no `pywrkr_active_users` and no
  `pywrkr_target_rate`, so these two stay in the gateway as the closing snapshot left them.
- Two runs that push to one Pushgateway overwrite each other, even with different tags.
- Each `--url-file` endpoint and each `--autofind` step overwrites the previous one.

Prometheus keeps the history that it scraped. To keep runs apart in the gateway itself, use one
gateway or one path prefix per run, or use the OTel export.

## Tags

```bash
pywrkr http://localhost:8080/ -d 30 \
    --tag environment=staging --tag build="$(git rev-parse --short HEAD)" \
    --otel-endpoint http://localhost:4318 --json results.json
```

Tags go to both exporters and to the `tags` object of the JSON file. Spaces around the key and the
value are removed. The same key given twice keeps the last value.

pywrkr sets some labels itself and overwrites a tag of the same name:

| Label | Set on |
|-------|--------|
| `export` = `interval` or `final` | Streamed snapshots |
| `step_users` | Every export of an `--autofind` step |
| `role` = `master` | All exports of a distributed master |
| `workers_reporting` | Snapshots streamed by a distributed master |
| `workers_expected`, `workers_reported` | The end-of-run export of a distributed master |

No label carries the target URL, so the pushes of a `--url-file` run cannot be told apart by
label. To compare endpoints in your backend, run each one separately with its own `--tag`.

## When metrics are sent

Without `--export-interval`, pywrkr exports once when the run ends. It does this before it prints
the report and writes the files, so that they can record a failure.

`--autofind` exports after every step. `--url-file` exports after every endpoint.

## Live streaming with `--export-interval`

```bash
pywrkr https://api.example.com/ -c 50 --rate 500 -d 1800 \
    --otel-endpoint http://collector:4318 --export-interval 10 --tag test=soak
```

pywrkr sends a snapshot every N seconds, and one last snapshot when the run ends. It then does the
normal end-of-run export. A run therefore produces three kinds of series:

| Push | `export` label | Numbers cover |
|------|----------------|---------------|
| Snapshot during the run | `interval` | Totals since the start; rates and latency of the last interval |
| Closing snapshot | `final` | Totals since the start; rates and latency of the time since the previous snapshot |
| End-of-run export | none | The whole run |

In a snapshot:

- `requests_total` and `errors_total` are cumulative.
- `requests_per_sec` and all latency values describe the interval only.
- Latency includes requests that failed or timed out, as in the end-of-run export.
- `duration_sec` is the time since the start.
- `transfer_bytes_per_sec` is always `0`. Only the end-of-run export carries it.
- Latency metrics are absent if no request finished in the interval.
- `active_users` is the number of virtual users running at that moment. It is present in `-u` runs
  only. In the closing snapshot the users have normally finished, so it is `0`.
- `target_rate` is the rate that `--rate` aims for at that moment, so it follows `--rate-ramp` and
  `--traffic-profile`. It is present in runs with `--rate` only. The closing snapshot has the target
  at the end of the run.

Ctrl-C or SIGTERM still sends the closing snapshot and the end-of-run export.

An interval keeps a random sample of at most 10,000 latencies, so that a snapshot does not hold up the
load at a high request rate. Its percentiles come from that sample. The mean and the maximum cover
every request.

A slow collector does not slow the load. Sending runs apart from sampling, with a queue of 8
snapshots. When the queue is full, new snapshots are dropped and counted. At the end pywrkr prints
one line:

```text
  Streaming export: 3 snapshot(s) exported
```

With a collector that cannot be reached it reads, for example:

```text
  Streaming export: 0 snapshot(s) exported, 4 never delivered (collector unresponsive)
```

`--export-interval` is rejected for `ws://` and `wss://` targets. They export once at the end.

## Distributed runs

Only the master exports. Workers send nothing to the collector.

```bash
export PYWRKR_WORKER_SECRET="$(openssl rand -hex 32)"   # the same value on every node
pywrkr https://api.example.com/ -u 1000 -c 1000 -d 1800 \
    --master --expect-workers 4 \
    --export-interval 10 --otel-endpoint http://collector:4318
```

`-u` is per worker, so this run has 4,000 users. See [distributed.md](distributed.md) for how to start
the workers.

- With `--export-interval`, the master asks the workers for progress and streams a cluster-wide
  snapshot on its own clock. The workers need no extra option.
- Totals are the sum of each worker's latest report, so they never go down.
- Percentiles and the mean come from the pooled samples of the workers (at most 1,000 per worker per
  report), not from averaged percentiles. Each worker counts by its number of requests in the
  interval, as in the final report. The maximum is exact.
- A worker with no report for three intervals is left out of the current window, with a warning.
  Its earlier requests stay in the totals.
- `active_users` and `target_rate` are the sums over the workers in the current window.
  `target_rate` is left out if one of them runs an older version that does not send it.
- `workers_reporting` is a label, so a change in its value starts a new series.
- After the run, the master exports the merged result, with or without `--export-interval`.

## Credentials in endpoints

An endpoint may carry credentials:

```bash
pywrkr http://localhost:8080/ -d 30 \
    --prom-remote-write 'http://user:pa%40ss@pushgateway:9091'
```

- They are sent as HTTP Basic authentication. Percent-encode special characters.
- Error messages, log lines, the JSON file and the HTML report show the endpoint without them.
  Query values are redacted too.
- Arguments are visible in the process list. For the OTel exporter you can use
  `OTEL_EXPORTER_OTLP_HEADERS` instead.
- Over plain `http` the credentials are not encrypted.

The exporters verify TLS certificates with their own defaults. `--ssl-verify` and `--ca-bundle`
apply to the target, not to the collector. See
[TLS verification](cli-reference.md#tls-verification).

## Redirects

pywrkr does not follow a redirect from an exporter endpoint. This keeps credentials and
`OTEL_EXPORTER_OTLP_HEADERS` away from another host. A 3xx answer is a failed export. Use the
final URL.

## Failures and exit code 4

A failed export does not stop the run or change its numbers. pywrkr:

1. logs an error on stderr;
2. prints a warning at the end of the report;
3. adds an entry to `export_errors` in the JSON file, and a banner to the HTML report;
4. exits with code 4, if nothing with a higher priority applies. See
   [Exit codes](cli-reference.md#exit-codes).

```text
  WARNING: metrics export failed (prometheus http://127.0.0.1:8931/nope): 3 of 3 streaming pushes failed (last: HTTP Error 404: Not Found)
  WARNING: metrics export failed (prometheus http://127.0.0.1:8931/nope): HTTP Error 404: Not Found
```

Each `export_errors` entry has:

| Key | Value |
|-----|-------|
| `exporter` | `otel`, `prometheus`, or `streaming` (snapshots dropped or never delivered) |
| `endpoint` | The endpoint, redacted |
| `error` | The reason |
| `phase` | `final` (end-of-run export) or `streaming` (all pushes of the run, as one entry) |

A failed snapshot counts even if later ones succeed.

## Grafana queries

The names depend on the path the data takes.

### Through the Pushgateway

Set the Prometheus scrape interval to no more than the export interval.

| Panel | Query |
|-------|-------|
| Throughput during the run | `rate(pywrkr_requests_total{export="interval"}[1m])` |
| Error ratio during the run | `rate(pywrkr_errors_total{export="interval"}[1m]) / rate(pywrkr_requests_total{export="interval"}[1m])` |
| p95 of the last interval (ms) | `pywrkr_latency_p95_ms{export="interval"}` |
| Achieved rate | `pywrkr_requests_per_sec{export="interval"}` |
| Target rate, to compare with the achieved rate | `pywrkr_target_rate{export="interval"}` |
| Active virtual users | `pywrkr_active_users{export="interval"}` |
| Result of the last run | `pywrkr_latency_p95_ms{export=""}` |

The achieved rate is the average of the last interval and the target rate is the value at its end.
On a steep ramp the achieved rate is therefore a little behind, even when the target is met.

### Through an OpenTelemetry collector

How a collector or backend turns OTel names into Prometheus names depends on its configuration.
With the usual translation, dots become underscores and no unit suffix is added, because pywrkr
sets no unit. So latency is `pywrkr_latency_p95`, not `pywrkr_latency_p95_ms`. The counters are
usually `pywrkr_requests_total` and `pywrkr_errors_total`. Check the names in your backend, then
use for example:

| Panel | Query |
|-------|-------|
| Throughput during the run | `pywrkr_requests_per_sec{export="interval"}` |
| Target rate | `pywrkr_target_rate{export="interval"}` |
| Active virtual users | `pywrkr_active_users{export="interval"}` |
| p95 of the last interval (ms) | `pywrkr_latency_p95{export="interval"}` |
| Total requests | `pywrkr_requests_total{export="interval"}` |

With `--autofind`, group by `step_users` to see each step as its own series.
