# Load modes

This page describes every way pywrkr generates HTTP load: how a run starts, how much it sends,
and how it ends. For the full option list, see the [CLI reference](cli-reference.md). For WebSocket
targets, see [protocols](protocols.md). For multi-step flows, see [scenarios](scenarios.md).

## Choosing a mode

| Mode | Select it with | Use it to |
|------|----------------|-----------|
| Duration | `-d` (default) | Push as hard as `-c` connections allow for a fixed time |
| Request count | `-n` | Send a fixed number of requests |
| Virtual users | `-u` with `-d` | Model users who pause between requests |
| Rate limited | add `--rate` | Hold a fixed, ramped or shaped request rate |
| Autofind | `--autofind` | Search for the largest number of users the target sustains |
| Multi-URL | `--url-file` | Run the same settings against several endpoints, one after another |

## Common options

| Option | Default | Meaning |
|--------|---------|---------|
| `-c`, `--connections` | 10 | Concurrent connections. Without `-u`, also the number of concurrent request loops |
| `-d`, `--duration` | 10 | Length of the run in seconds (decimals allowed) |
| `-n`, `--num-requests` | none | Total number of requests |
| `-t`, `--threads` | 4 | No effect; accepted so that wrk-style command lines work. pywrkr is a single asyncio process, so set the load with `-c` or `-u` |
| `--timeout` | 30 | Timeout per request in seconds |

`-c`, `-t` and `-n` must be at least 1. `-d` and `--timeout` must be greater than 0.

## Duration mode

```bash
pywrkr http://localhost:8080/ -c 100 -d 30
```

Each of the `-c` loops sends a request, waits for the response, and sends the next one at once.
The run lasts `-d` seconds. Without `-d`, `-n` or `-u`, it lasts 10 seconds.

At the end of the duration pywrkr stops starting requests:

- A request in flight gets at most 2 more seconds to finish. After that pywrkr cancels it and does
  not count it.
- A request's timeout is the smaller of `--timeout` and the time left plus 1 second. A target that
  is much slower than the time left therefore produces `TimeoutError` entries at the end of a run.
  The steps of [autofind](#the-end-of-a-step) do not do this.

The reported duration can be a little longer than `-d` because of this drain.

With `--rate`, the next request can be due only after the end of the run. The run then stays idle
until `-d` is over, so the throughput covers the whole duration.

## Request-count mode

```bash
pywrkr http://localhost:8080/ -n 10000 -c 50
```

The loops share one counter. The run ends when `-n` requests have been sent and answered. Each
request has the full `--timeout`.

`-n` cannot be combined with `-d` or `-u`. In a [scenario](scenarios.md) run, each step counts as
one request.

## Virtual users

```bash
pywrkr http://localhost:8080/ -u 500 -c 500 -d 300 --ramp-up 30 --think-time 1.0
```

Each virtual user repeats this cycle until the duration ends:

1. Send a request.
2. Wait for the response.
3. Pause for the think time.

| Option | Default | Meaning |
|--------|---------|---------|
| `-u`, `--users` | none | Number of virtual users. Enables this mode |
| `-d`, `--duration` | none | Required with `-u` |
| `--ramp-up` | 0 | Seconds over which the users start. Must be shorter than `-d` |
| `--think-time` | 1.0 | Mean pause between a user's requests, in seconds. `0` disables it |
| `--think-jitter` | 0.5 | Random spread of the pause, from 0 to 1 |

- **Ramp-up.** pywrkr starts one user every `ramp-up / users` seconds. The ramp-up is part of the
  duration. With `--ramp-up 0` all users start at once.
- **Jitter.** Each pause is a random value between `think-time * (1 - jitter)` and
  `think-time * (1 + jitter)`. The defaults give 0.5 to 1.5 seconds.
- **Cookies.** Each virtual user has its own cookie jar. `--no-session-cookies` ignores
  `Set-Cookie`.
- `--ramp-up`, `--think-time` and `--think-jitter` shape virtual-user runs. A duration or
  request-count run without a scenario ignores them. For think time in scenario runs, see
  [scenarios](scenarios.md).

### Connections and client-side queueing

With `-u`, the connection pool holds `min(users, -c)` connections. `-c` defaults to 10, so
`-u 500` alone sends everything through 10 connections.

A user who finds no free connection waits for one inside pywrkr. **That wait is part of the
recorded latency.** The report then describes the client, not the server.

pywrkr warns when users outnumber the pool and either the think time is 0 or a scenario is in use:

```text
WARNING [pywrkr.workers] 30 virtual users share a pool of 10 connections with no think time; users will queue on the client and that wait is measured as latency. Pass -c 30 (or larger) to size the pool to the offered load.
```

Think time lets users share a smaller pool, but only while the responses are fast. No warning
appears if a slow target fills the pool anyway. To be safe, pass `-c` equal to `-u`.

## Rate limiting

`--rate` caps the number of requests per second. The limit is global: all loops or users share it.

```bash
# 500 requests per second for 30 seconds
pywrkr http://localhost:8080/ --rate 500 -c 50 -d 30

# 200 requests at 50 per second
pywrkr http://localhost:8080/ --rate 50 -n 200
```

| Option | Default | Meaning |
|--------|---------|---------|
| `--rate` | none | Target requests per second. Must be greater than 0 |
| `--rate-ramp` | none | Change the rate linearly from `--rate` to this value over `-d` |
| `--traffic-profile` | none | Shape the rate over time, see [Traffic profiles](#traffic-profiles) |
| `--fail-on-rate` | off | Minimum achieved rate as a percentage of the target |

`--rate-ramp` requires `--rate` and `-d`, must be greater than 0, and cannot be combined with
`--traffic-profile`. It can be lower than `--rate`, which ramps down.

```bash
# 100 requests per second at the start, 1000 at the end
pywrkr http://localhost:8080/ --rate 100 --rate-ramp 1000 -c 200 -d 60
```

### How the limiter behaves

- The rate is a schedule. Each send slot is the point on the rate curve at which one more request
  is due.
- `--rate` is an upper bound. You need enough `-c` (or `-u`) to reach it: a loop that waits for a
  response cannot send. With 10 connections and 1 second responses, you get about 10 requests per
  second whatever `--rate` says.
- After a stall of the server or the client, the limiter catches up at most 0.1 s of the schedule.
  It does not send the rest of the missed requests. They appear as a shortfall.
- A phase of the curve that asks for 0 requests per second sends nothing, except a request whose
  slot straddles the boundary.
- With `-u`, the rate cap and the think time both apply.
- In a scenario run, the limit counts steps.

### Rate results and shortfall

A shaped or rate-limited run adds these lines to the report:

```text
  Target RPS:        300.00
  Actual RPS:        102.00
  Rate Window:       3.000s of 3.193s (in-flight drain excluded)
  ...
  WARNING: achieved 102.00 rps of the 300.00 target (66% of the requested load was not sent). Raise --connections (or lower --rate) if the target matters.
```

- `Actual RPS` is the request count divided by the send window. The window is `-d`, or for `-n` the
  time the limiter spent releasing requests. It excludes the wait for the last responses.
- `Rate Window` appears when the window and the total duration differ.
- `Ramp Target RPS` appears with `--rate-ramp`, and `Traffic Profile` with `--traffic-profile`.
- For a ramp or a profile, the target used for judging is the average the curve asks for over the
  window. `Target RPS` still shows the base `--rate`.
- The warning appears when the run misses the target by more than 10%, or by more than
  `--fail-on-rate` allows. With `-u` it suggests `--users` or a lower `--think-time`.

`--fail-on-rate` turns a shortfall into exit code `1`. It takes a value above 0 and at most 100 and
requires `--rate`. A threshold breach (`2`) or a baseline regression (`3`) takes precedence, see
[exit codes](cli-reference.md#exit-codes). An interrupted run is not judged.

```bash
pywrkr http://localhost:8080/ --rate 300 -c 100 -d 30 --fail-on-rate 95
```

The `--json` file holds `target_rps`, `rate_achieved`, `rate_shortfall_pct`, `rate_limit_waits`
(how often the limiter made a loop wait), `config.fail_on_rate` and a `rate_verdict` object:

```json
{"window_sec": 3.0, "target_rps": 100.0, "achieved_rps": 100.0, "shortfall_pct": 0.0,
 "tolerance_pct": 10.0, "passed": true, "fail_on_rate": null, "floor_failed": false}
```

For how rates split between workers, see [distributed mode](distributed.md).

## Traffic profiles

A traffic profile changes the target rate over the run. It requires `--rate` and `-d`, and cannot
be combined with `--rate-ramp`.

```bash
pywrkr http://localhost:8080/ --rate 1000 -c 200 -d 120 --traffic-profile "sine:cycles=3,min=0.2"
```

The syntax is `name` or `name:key=value,key=value`. An unknown profile, an unknown parameter or an
invalid value stops the run with exit code `64` before any request.

| Profile | Shape |
|---------|-------|
| `sine` | Smooth wave between `min` and the base rate |
| `step` | Fixed levels of equal length |
| `sawtooth` | Linear climb from `min` to the base rate, then a drop, repeated |
| `square` | Base rate and low rate in turn |
| `spike` | Low baseline with regular bursts |
| `business-hours` | A 24-hour day compressed into the run |
| `csv:FILE` | The curve in a CSV file |

### sine

| Parameter | Default | Meaning |
|-----------|---------|---------|
| `cycles` | 2 | Number of full waves in the run |
| `min` | 0.1 | Lowest rate as a fraction of `--rate`, from 0 to 1 |

The wave starts halfway between `min` and the base rate and rises first.

### step

| Parameter | Default | Meaning |
|-----------|---------|---------|
| `levels` | required | Comma-separated requests per second, each 0 or more |

```bash
pywrkr http://localhost:8080/ --rate 1000 -c 200 -d 90 --traffic-profile "step:levels=100,500,1000"
```

The levels are **absolute** rates. `--rate` is still required but does not scale them.
`step:100,500,1000` is also accepted. Each level lasts `duration / number of levels`.

### sawtooth

| Parameter | Default | Meaning |
|-----------|---------|---------|
| `cycles` | 3 | Number of climbs in the run |
| `min` | 0.1 | Starting rate of each climb as a fraction of `--rate`, from 0 to 1 |

### square

| Parameter | Default | Meaning |
|-----------|---------|---------|
| `cycles` | 3 | Number of high and low pairs. Each phase is half a cycle, high first |
| `low` | 0.2 | Low rate as a fraction of `--rate`, from 0 to 1 |

### spike

| Parameter | Default | Meaning |
|-----------|---------|---------|
| `interval` | 10 | Seconds from one spike start to the next, above 0 |
| `spike_dur` | 2 | Length of each spike in seconds, above 0 |
| `multiplier` | 5 | Spike rate is `--rate * multiplier` |
| `baseline` | 0.2 | Rate between spikes is `--rate * baseline` |

A spike starts at second 0. With `--rate 200` and the defaults, the run alternates between 1000 and
40 requests per second. Here `--rate` is neither the peak nor the baseline.

### business-hours

It takes no parameters. Hour 0 is the start of the run and hour 24 is its end.

| Hours | Rate as a share of `--rate` |
|-------|-----------------------------|
| 0 to 6 | 5% |
| 6 to 9 | Climbs from 5% to 100% |
| 9 to 17 | 100%, dipping to 85% in the middle |
| 17 to 21 | Falls from 100% to 5% |
| 21 to 24 | 5% |

### CSV replay

```bash
pywrkr http://localhost:8080/ --rate 1000 -c 200 -d 120 --traffic-profile "csv:traffic.csv"
```

Everything after `csv:` is the file path. The first column is the time in seconds from the start of
the run. The second column is the rate:

```csv
time_sec,rate
0,100
30,500
60,1000
```

```csv
time_sec,multiplier
0,0.1
30,0.5
60,1.0
```

- A first row whose first cell is not a number is a header. If a header cell is `multiplier` or
  `factor`, the values scale `--rate`. Otherwise they are absolute requests per second. A first row
  with a number only in the second cell (`O,10`) is refused.
- The file is UTF-8, with or without a byte order mark.
- Rows with fewer than two columns are skipped. Extra columns are ignored.
- pywrkr interpolates linearly between points. It holds the first value before the first point and
  the last value after the last point. Points after `-d` are never reached.
- A repeated time is a step: from that time the last row with that time applies.
- Times must be finite and must not decrease. Values must be finite and not negative.

## Autofind

Autofind runs a series of short virtual-user tests with a growing number of users, and reports the
largest number that passes.

```bash
pywrkr http://localhost:8080/ --autofind --max-p95 2.0 --max-error-rate 0.5 --step-duration 15
```

| Option | Default | Meaning |
|--------|---------|---------|
| `--autofind` | off | Enable autofind |
| `--max-error-rate` | 1.0 | A step fails when its error rate in percent is above this, 0 or more |
| `--max-p95` | 5.0 | A step fails when its p95 latency in seconds is above this, more than 0 |
| `--step-duration` | 30 | Length of each step in seconds, more than 0 |
| `--start-users` | 10 | Users in the first step, at least 1 |
| `--max-users` | 10000 | Upper limit of the ramp, above `--start-users` |
| `--step-multiplier` | 2.0 | Growth factor per step, above 1 |

The search works like this:

1. Run a step with `--start-users` users.
2. If it passes, multiply the users by `--step-multiplier` and run the next step. The ramp stops
   when the next count is above `--max-users`, so `--max-users` itself is tested only if the
   sequence lands on it.
3. After the first failing step, binary search between the last passing and the failing count. It
   stops when the gap is at most 10% of the passing count.
4. Report the largest passing count. If the first step fails, the result is
   `could not be determined`.

If no step fails, the ramp ends without a limit. The largest passing count is then only a lower
bound that depends on the options, and the result says so:
`Sustainable load: at least 20 users (no step failed up to --max-users 35)`. Raise `--max-users` to
find the limit.

A step also fails when it sends no request, when nothing is answered, or when the target stops
answering (see [The end of a step](#the-end-of-a-step)). An HTTP status of 400 or higher counts as
an error.

```text
============================================================
  AUTOFIND RESULTS
============================================================
  Maximum sustainable load: 120 users

  Step Results:
  Users |      RPS |       p50 |       p95 |       p99 | Errors | Status
     20 |    163.3 |   20.38ms |   40.02ms |   64.63ms |   0.0% | OK
     40 |    216.0 |   82.89ms |  111.67ms |  153.43ms |   0.0% | OK
     80 |    216.9 |  268.33ms |  297.10ms |  325.38ms |   0.0% | OK
    160 |    217.6 |  633.31ms |  672.42ms |  694.21ms |   0.0% | FAIL
    120 |    217.5 |  449.60ms |  478.64ms |  511.55ms |   0.0% | OK
    140 |    217.4 |  538.54ms |  568.99ms |  638.76ms |   0.0% | FAIL
    130 |    217.2 |  493.43ms |  524.16ms |  571.92ms |   0.0% | FAIL
============================================================
```

Each step starts all its users at once. It gets a connection pool of at least its user count, so
the ramp does not measure client-side queueing. A larger `-c` still applies.

### The end of a step

After `--step-duration` seconds a step sends no more requests. It waits for the open ones for up to
`--max-p95` more seconds (at least 1), or until their `--timeout`. A step with a slow target can
therefore take that much longer. A request that uses its full `--timeout` is a `TimeoutError`, as
always.

A request that is still open after that is cut off:

- It is not in the number of requests or errors.
- It was slower than `--max-p95`, so the time it waited counts in p50, p95 and p99. When more than 5%
  of the requests are cut off, the p95 is above the limit and the step fails. A percentile that comes
  from such a request is a minimum: the answer would have taken longer.
- The status shows the number, for example `OK (2 cut off)`. The `--json` file has it as `cut_off`.

A target that hangs in the middle of a step leaves only one open request per user. That can be too
little for both limits, so a step also fails, as `FAIL (stalled, 5 cut off)`, in these two cases:

- The last three requests of the step got no answer: they were cut off or timed out. With one or two
  users, one request per user is enough.
- Requests were cut off after a longer wait than any answer of the step took, and the error rate is
  above `--max-error-rate` when they count as errors.

### What autofind accepts

Autofind sends plain, unauthenticated GET requests to the URL.

- These options apply: `--think-time`, `--think-jitter`, `-R`, `--timeout`, `--max-response-bytes`,
  `--no-keepalive`, `-c`,
  `-v` (for the requests of every step),
  the TLS options, `--json`, `--tag`, `--otel-endpoint`, `--prom-remote-write` and
  `--export-interval`.
- These are refused with exit code `64`: `-m`, `-H`, `-b`, `-p`, `-A`, `-C`, `-l`, `-n`, `-u`,
  `-d`, `--rate`, `--rate-ramp`, `--traffic-profile`, `--threshold`, `--url-file`, `--master`,
  `--scenario`, `--data`, `--data-strategy`, `--ramp-up`, `--http2`, `--follow-redirects`,
  `--no-read-body`, `--no-session-cookies`, `--latency-breakdown`, `--live`, `--csv`, `-w`,
  `--html-report`, `--baseline`, `--save-baseline`, `--fail-on`, `--strict-config` and
  `--compare-format`.

The exit code is `0` when a step passed, `2` when no step passed, `1` when every request in every
step failed or got no answer, `4` for a failed metrics export on an otherwise passing run, and `130`
after an interrupt. See [exit codes](cli-reference.md#exit-codes).

The `--json` file holds `max_sustainable_users`, `limit_found` (`false` when the count is only a
lower bound), `interrupted` and one entry per step in `steps`
(`users`, `rps`, `p50`, `p95`, `p99`, `error_rate`, `total_requests`, `total_errors`, `passed`).
See [output](output.md).

## Multi-URL mode

`--url-file` runs a full benchmark for each URL in a file, one after another. It then prints a
comparison table.

```bash
pywrkr --url-file urls.txt -c 50 -d 30
```

Each endpoint gets the whole `-c`, `-d`, `-n`, `-u` or `--rate` setting. Three endpoints with
`-d 30` take about 90 seconds.

### URL file format

```text
# One entry per line: [METHOD] URL
http://localhost:8080/api/users
GET http://localhost:8080/api/products
POST http://localhost:8080/api/orders
```

- Blank lines and lines that start with `#` are ignored.
- The method is optional and case-insensitive: `GET`, `POST`, `PUT`, `DELETE`, `PATCH`, `HEAD` or
  `OPTIONS`. The default is `GET`.
- Each URL must be `http://` or `https://`. WebSocket URLs are not allowed.
- Nothing may follow the URL, including a comment. Write a space in a URL as `%20`.

A missing or empty file, an unknown method or an invalid line stops the run with exit code `64`.

### Shared settings

- Headers, body, authentication, cookies and the other options apply to every endpoint.
- The method comes from the file, so `-m` has no effect. A URL on the command line has no effect
  either.
- `--url-file` cannot be combined with `--autofind` or `--master`.

### Results

Each endpoint prints its own report. The comparison table follows:

```text
    #  Method  URL                                         Reqs       RPS       p50       p95       p99   Errs   SLO
  ───  ─────── ──────────────────────────────────────── ─────── ───────── ───────── ───────── ───────── ────── ─────
    1  GET     http://127.0.0.1:18431/                    1,740     869.2    5.81ms    5.94ms    6.04ms   0.0%  PASS
    2  GET     http://127.0.0.1:18431/api/users           1,729     862.0    5.82ms    5.96ms    6.09ms   0.0%  PASS
    3  POST    http://127.0.0.1:18431/api/orders          1,720     857.7    5.85ms    5.96ms    6.21ms   0.0%  PASS

==========================================================================================
  Total: 3 endpoints, 5,189 requests, 0 errors, 10.13KB transferred
  Thresholds: all 3 endpoints passed
==========================================================================================
```

- The `SLO` column and the `Thresholds:` line appear with `--threshold`. Each endpoint is checked
  on its own, and any breach gives exit code `2`.
- `--json` writes one combined file with an `endpoints` list, see [output](output.md).
- With two or more entries, `--html-report r.html` writes `r-1.html`, `r-2.html` and so on, and
  `-e r.csv` writes `r-1.csv`, `r-2.csv`. The number is the position in the file. With one entry
  the path is used as given.
- The exit code is the most severe one among the endpoints, see
  [exit codes](cli-reference.md#exit-codes).

To compare each endpoint with an earlier run, see
[baselines with `--url-file`](ci.md#baselines-with---url-file).

## Cache-busting

`-R` (`--random-param`) appends a unique `_cb=<32 hex characters>` query parameter to every
request. Existing query parameters and the URL fragment are kept.

```bash
pywrkr http://localhost:8080/ -R -c 50 -d 30
```

Use it to measure the origin server instead of a CDN or proxy cache. It works in duration,
request-count, virtual-user, autofind, multi-URL and scenario runs (HTTP steps). It is not
available for WebSocket targets.

## Skipping the response body

By default pywrkr retains up to 16 MiB per HTTP response body it reads, measured after
decompression. For larger benchmarks, set a positive byte limit such as
`--max-response-bytes 67108864` (64 MiB). Allow memory for each concurrent request and for
temporary buffers used by the HTTP client's decoder.

A body over the limit stops the request and counts as one `ResponseTooLargeError`. Its status
and partial body are discarded. With `--follow-redirects`, the limit applies to the final response
and to each intermediate body read by `--http2`. The default backend releases intermediate
responses without reading them.

`--no-read-body` releases the response without reading the body:

```bash
pywrkr http://localhost:8080/large.json --no-read-body -c 100 -d 30
```

Think twice before you use it. It changes what you measure:

- Latency no longer includes receiving the body.
- `Total Transfer` and the transfer rate count only what pywrkr read, often 0. `--json` records
  `config.read_body: false`.
- `pywrkr compare` warns when one run read bodies and the other did not.
- It does not reliably make a run faster. On large bodies it can be slower, because the connection
  must still be drained before it can carry the next response.

pywrkr still reads the body when something needs it: `-l`, `-v 3` or higher, or a scenario step with
an `extract` rule or a body assertion. The choice is made per step. With `--http2` the flag has no
effect.

## Interrupting a run

Press Ctrl-C, or send `SIGINT` or `SIGTERM`, to stop a run early.

- **First signal.** pywrkr stops starting requests. Requests in flight get up to 2 seconds (or
  `--timeout`, if shorter) to finish, then pywrkr cancels them without counting them. It prints the
  report, writes the output files and evaluates thresholds. The report says
  `Interrupted:       yes — partial results` and the JSON has `"interrupted": true`.
- **Second signal.** pywrkr cancels the requests in flight at once. When the run is already over and
  pywrkr is about to exit, it is ignored, and one more signal ends pywrkr at once.

The exit code is `130`, whatever the results. Also:

- The rate is not judged, and `--save-baseline` leaves its file unchanged.
- With `--url-file`, the current endpoint stops and the remaining ones are skipped. The summary and
  `--json` cover the endpoints that ran.
- With `--autofind`, the ramp ends. The step in progress is marked `INTERRUPTED`, the result is
  inconclusive, and `max_sustainable_users` is `null`.
- With `--master`, see [distributed mode](distributed.md).

The graceful stop relies on asyncio signal handlers, which Windows does not provide.
