# Distributed mode

One master sends a test configuration to several workers, the workers generate the load, and the
master merges their results into one report. This page is the reference for that mode.

## Setup

```bash
# The same secret on the master and on every worker
export PYWRKR_WORKER_SECRET='<shared secret>'   # for example: openssl rand -hex 32

# On the master host: wait for 3 workers
pywrkr http://target.example.com:8080/ --master --expect-workers 3 -c 100 -d 60

# On each worker host
pywrkr --worker master-host:9220
```

Start the master first. A worker that cannot reach the master exits 1. It does not retry.

The master sends no load. It reads the scenario file, data files, request body and traffic profile,
and sends their contents to the workers. All other request settings, including credentials and TLS
settings, also come from the master. A worker takes no URL and ignores the request options on its
own command line. A `--ca-bundle` is sent as a path, so the file must exist at that path on every
worker.

For a local test, keep everything on loopback. No secret is needed:

```bash
pywrkr http://127.0.0.1:8080/ --master --expect-workers 2 --bind 127.0.0.1 -c 10 -n 1000
pywrkr --worker 127.0.0.1:9220     # run this twice, in two other terminals
```

`-v` on the master applies to the workers too, so `-v 3` and `-v 4` print request lines on each
worker's stderr. A worker takes no option but `--worker-secret`: everything else comes from the
master.

The master and the workers print warnings and errors only. A worker that succeeds prints nothing.
The master prints the merged report when the run ends.

## Options

| Option | Default | Description |
|--------|---------|-------------|
| `--master` | off | Run as master. Needs a URL and `--expect-workers`. |
| `--expect-workers N` | required | Number of workers to wait for. At least 1. Extra connections are rejected. |
| `--bind HOST` | `0.0.0.0` | Address the master listens on. A non-loopback address needs a secret. |
| `--port PORT` | `9220` | Port the master listens on. |
| `--worker-wait-timeout SECONDS` | `300` | How long the master waits for all workers. Also `PYWRKR_WORKER_WAIT_TIMEOUT`. Positive number. Master only. |
| `--allow-partial` | off | Accept a run in which some workers returned no result. Master only. |
| `--worker HOST:PORT` | | Run as worker and connect to that master. `[::1]:9220` works for IPv6. |
| `--worker-secret SECRET` | | Shared secret, for both roles. Also `PYWRKR_WORKER_SECRET`, which keeps it out of the process list. |

A worker waits at most 300 seconds for the configuration after it connects. With a
`--worker-wait-timeout` above 300, start the workers close together.

`--master` cannot be combined with `--autofind`, `--url-file` or a `ws://`/`wss://` target. A
scenario with `ws:` steps does run distributed. A master needs the URL argument even when the
scenario has a `base_url`.

## How the load is split

| Setting | Split |
|---------|-------|
| `-n` | Cluster total, divided. `-n 1000` with 3 workers is 334, 333, 333. |
| `--rate`, `--rate-ramp` | Cluster total, divided evenly. Multiplier traffic profiles scale each share. |
| Absolute traffic profiles (`step` levels, CSV with rates) | **Not divided.** Every worker runs the full levels. |
| `-u` | **Per worker.** `-u 100` with 3 workers is 300 virtual users. |
| `-c`, `-t` | Per worker. |
| `-d`, `--ramp-up`, `--think-time` | Every worker uses the same value. |
| Data sets with `unique` or `sequential` | Each worker gets its own slice of the rows. |
| Data sets with `loop` or `random` | Every worker gets all rows. |

With `--rate`, the workers take turns, so together they follow the schedule of a single run. For
example, two workers at 10 requests per second and `-n 5`: the first sends at 0, 0.2 and 0.4 s, the
second at 0.1 and 0.3 s. Each worker counts from the moment it receives its configuration. A run
with fewer requests than workers in its duration leaves some workers without a request.

## Secrets and what they protect

With a secret, master and worker prove to each other that they know it (HMAC-SHA256
challenge-response, with nonces from both sides). The worker accepts a configuration only after the
master's proof. Without a secret:

- a master refuses to start on a non-loopback `--bind`, the default `0.0.0.0` included;
- a worker refuses to connect to a non-loopback master.

Without that rule, anything that reaches the master's port could register as a worker, receive the
credentials of the run and return false results. Anything a worker connects to could tell it what to
attack.

The secret authenticates. It does **not** encrypt. The channel is plain TCP, so the configuration
(basic auth, headers, cookies, body, data rows) and the results travel in clear text. It also does not
protect the connection after the handshake: someone on the path can relay the handshake and then read
or change later messages. Use a trusted network or a tunnel (SSH, WireGuard, a service mesh). pywrkr
has no TLS for this channel.

## Checks a worker makes

Whatever the secret, a worker refuses a configuration when:

- the target, or a legacy OTel or Prometheus endpoint sent by an older master, has a scheme other
  than `http://` or `https://`;
- a scenario `ws:` step is not a `ws(s)://` or `http(s)://` URL, or an HTTP step path could move the
  request to another host;
- a traffic profile names a file on the worker;
- the CA bundle cannot be loaded on the worker (when verification is on and the run uses TLS);
- a TLS run uses request credentials without certificate verification or the
  `--allow-insecure-credentials` opt-out;
- the configuration is malformed, including a run without a stopping condition;
- `--http2` is requested and the worker lacks the `pywrkr[http2]` extra, or has
  `PYWRKR_DENY_PRIVATE_TARGETS` set.

Headers and tags must map strings to strings, and cookies must be a list of `name=value` strings.
A WebSocket step's `hold` travels as a nonnegative number of seconds. An omitted or null value
disables the hold. Feeder strategies must be `loop`, `sequential`, `random`, or `unique`. An
omitted strategy defaults to `loop`. Each feeder row must map strings to strings. A worker's
share of a consuming feeder can be empty.

A worker needs a positive duration or a request count. Virtual users have a default duration
of 60 seconds and cannot be combined with a request count. A worker assigned zero requests
finishes without sending any.

A refusal is sent to the master, which logs it. The worker exits 1. Optional packages that the
master's own options need, such as `pywrkr[http2]`, must be installed on the master too. A protocol
message larger than 256 MiB is rejected. The length of a run cannot make a result that large,
because a result holds a limited number of samples (see [architecture.md](architecture.md)).

A link-local or cloud metadata host (such as `169.254.169.254`) is allowed but logged as a warning.
To refuse non-public targets, set `PYWRKR_DENY_PRIVATE_TARGETS` on the worker. See
[protocols.md](protocols.md#refusing-private-addresses).

## Results

The master pools the latency samples of all workers, weighted by the requests of each worker, and
computes percentiles from them. Virtual users (`-u`) and connections (`-c`) are the sums over the
workers that reported. Min, max, mean, stdev and connection counts cover every request. The
duration is the longest duration that a worker measured, and requests per second is total requests
divided by it. Thresholds, `--baseline`, `--fail-on`, `--fail-on-rate`, `--json`, `--csv` and
`--html-report` apply to the merged result on the master.

The master discards a worker result if its reported send span exceeds the time since the master
started distributing the configuration plus one closing interval. At a fixed rate, that interval
is one request at the cluster rate, even when a worker sent just one request. For a ramp or
traffic profile, the closing interval can be as long as the elapsed time. To account for clock
drift between hosts, the master adds 0.02% to the elapsed time, up to one second, before
calculating this limit.

```text
  Duration:          2.00s
  Connections:       20
  Total Requests:    1,000
  Total Errors:      0
  Requests/sec:      500.59
  Target RPS:        500.00
  Actual RPS:        500.00
```

`Connections` is `-c` times the number of workers that reported.

The `tags` in JSON output, and in exported metrics, include `workers_reported` and
`workers_expected`. A worker from an older version sends no WebSocket statistics. The master then
logs a warning and leaves the `websocket` section out.

Workers evaluate every `assert_*` rule of a scenario. A worker from an older version skips
`assert_json`, `assert_header`, `assert_body_regex` and `assert_max_latency`. If the scenario uses
one of these, the master discards that worker's result with an error, and the run is a
[partial run](#partial-runs).

A worker of version 6.0.0 or earlier sends samples only. Above 100,000 requests the master then logs
a warning, and takes the min, max, mean, stdev and connection counts of that worker from its sample.
An older master accepts the result of a newer worker, but reports the min and max of the samples.
Use the same version on all nodes.

### Worker result limits

The master discards an oversized result and logs the field that exceeded its limit. The other
workers' results still count. In addition to the 256 MiB message limit, each worker can send up to
100,000 `rps_timeline` entries, 100,000 latency breakdowns and four HTTP version counters
(`1.1`, `2`, `3` and `unknown`). With `--verify-length`, the master allows one target per
configured scenario step, or one for a single URL, with up to 1,000 distinct lengths per target.

Step statistics share 500 names and one `[other steps]` row. Steps with latency samples share a
budget of 80,000 samples, with a minimum capacity of 10,000 per step. A worker of version 6.0.0
or earlier sends every step latency. The master accepts up to 5,010,000 such samples in total,
the most a current worker can send across all 501 rows. Long runs with older workers can exceed
this limit even when the result fits in one message.

### Throughput timeline

Each worker counts completed requests per second from its own start and sends the list
(`rps_per_second`). The master adds the lists second by second. The nodes therefore line up only as
well as their start times, usually within a second. If a worker sends no such list, `rps_per_second`
is empty in the merged result, and the timeline is built from `rps_timeline`.

### Live metrics

With `--export-interval` and `--otel-endpoint` or `--prom-remote-write`, workers send progress to the
master and the master exports cluster-wide values, tagged `role=master`. Exporter URLs and any
credentials in them stay on the master. A worker that is silent for more than three intervals is
left out of the current window. See [observability.md](observability.md).

## Partial runs

If fewer workers return a result than `--expect-workers`, the run applied less load than you asked
for. The master still prints the merged report, and exits 1. `--allow-partial` accepts it. The
`workers_reported` and `workers_expected` tags identify a partial run in both cases.

A worker is missing when it refused the run, sent something invalid, lost its connection or did not
answer in time. The master waits for results for three times `-d` plus 120 seconds. A run without `-d`
has no such limit, because its length is not known: the master waits for every worker that is still
connected. Press Ctrl-C to stop such a run and get the results so far.

If not all workers connect within `--worker-wait-timeout`, no load runs and the master exits 1. A
worker that disconnects during this wait gives its place back, with a warning, so a restarted worker
can connect. The run starts only when all workers are connected.

When the host of a worker loses its power or its network, the connection is not closed. The master
then notices the loss after about two minutes without an answer from that host.

## Exit codes

The general table is in [cli-reference.md](cli-reference.md#exit-codes).

Master:

| Code | When |
|------|------|
| 0 | Clean run |
| 1 | Workers did not connect in time, no results, a missing worker without `--allow-partial`, every request failed, a crashed connection or virtual user on a worker, `--fail-on-rate` missed, or an output file not written |
| 2 | A `--threshold` failed |
| 3 | A `--fail-on` rule fired or could not be evaluated |
| 4 | Only the metric export failed |
| 64 | Invalid command line, for example no secret on a non-loopback bind |
| 130 | The master was interrupted, or a worker's result says it was interrupted |

Worker:

| Code | When |
|------|------|
| 0 | The run finished and the results reached the master. Failed requests do not change this. |
| 1 | Master unreachable or lost, authentication failed, no configuration, refused configuration, or results not sent |
| 64 | Invalid command line |
| 130 | The run was cut short by Ctrl-C, SIGTERM or the master's stop request |

## Interrupts

- **Ctrl-C or SIGTERM on the master** sends every worker a stop message. Each worker ends its load,
  sends what it measured and exits 130. The master waits up to 10 seconds, merges the results, marks
  the report `interrupted` and exits 130. A worker that does not answer is dropped with a warning and
  may still be sending load. A second Ctrl-C ends the master at once, without a report.
- **While the master still waits for workers**, an interrupt closes the connections. The master writes
  a report with zero requests and exits 130. The connected workers exit 1.
- **Ctrl-C or SIGTERM on a worker** stops that worker only. It sends its partial result and exits 130.
  The other workers finish. The master then marks the merged run `interrupted` and exits 130.
- **A lost master**: a worker whose connection drops during the run stops its load at once and exits 1.
  If the connection dies without being closed, the worker notices only when it next sends.

## Version compatibility

Run the same pywrkr version on the master and on every worker. With a secret, a peer that uses an
older handshake is refused in both directions, and the log says to upgrade. Without a secret, or
between versions that share the handshake, nothing checks the version. An old worker may then ignore
the stop message or omit result fields. When you upgrade a running setup, upgrade the workers first.
