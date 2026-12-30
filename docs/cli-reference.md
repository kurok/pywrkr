# CLI reference

This page lists every command-line option of `pywrkr` and its subcommands, with exit codes,
credential handling, TLS verification and environment variables.

## Synopsis

```text
pywrkr URL [options]
pywrkr compare BASELINE CURRENT [options]
pywrkr summary RESULTS [options]
pywrkr har-import HAR_FILE [options]
pywrkr openapi-import SPEC [options]
```

A subcommand name must be the first argument. `-h` / `--help` prints the help of the main command or
of a subcommand.

`URL` is an `http://`, `https://`, `ws://` or `wss://` address with a host. It may not contain
whitespace or control characters. Write a space as `%20`. You can leave `URL` out with `--url-file`,
with `--worker`, or with a `--scenario` file that has a `base_url`.

A command-line error prints a message and exits `64` before any request. So does a named input file
that cannot be read. An input file can also be a pipe, such as `<(cmd)`, and a text file may start
with a UTF-8 byte order mark. A missing `--baseline` file is
[reported after the run](ci.md#missing-or-invalid-baseline).

## Main command

### Load shape

See [Load modes](load-modes.md).

| Option | Default | Allowed values and notes |
|---|---|---|
| `-c`, `--connections` | `10` | Integer >= 1. Concurrent connections. With `--http2`: concurrent streams. With `ws://`: sockets. With `-u`: the pool holds at most this many connections (never more than the user count) |
| `-d`, `--duration` | `10` | Seconds, > 0. Conflicts with `-n` |
| `-n`, `--num-requests` | none | Integer >= 1. Send exactly this many requests. Conflicts with `-d`, `-u` |
| `-t`, `--threads` | `4` | Integer >= 1. No effect; accepted so that wrk-style command lines work. pywrkr is a single asyncio process. Set the load with `-c` or `-u` |
| `--timeout` | `30` | Seconds per request, > 0 |

### Virtual users

| Option | Default | Allowed values and notes |
|---|---|---|
| `-u`, `--users` | none | Integer >= 1. Turns on user simulation. Needs `-d`. Conflicts with `-n` |
| `--ramp-up` | `0` | Seconds, >= 0 and less than the duration. Staggers the start of users (`-u`) or sockets (`ws://`). Other modes ignore it |
| `--think-time` | `1.0` | Mean pause in seconds between requests of one user, >= 0. Used by `-u`, `--autofind` and `--scenario` |
| `--think-jitter` | `0.5` | `0` to `1`. `0.5` means the pause varies by +/-50% |

A `--scenario` run also pauses for `--think-time` when neither the step nor the scenario sets
`think_time`. This applies without `-u` too. Use `--think-time 0` to send such steps back to back.
A `think_time: 0` in the file means no pause, whatever `--think-time` is.

### Rate and traffic shaping

| Option | Default | Allowed values and notes |
|---|---|---|
| `--rate` | none | Target requests per second, > 0. Shared by all connections or users |
| `--rate-ramp` | none | End rate, > 0. The rate moves linearly from `--rate` to this value. Needs `--rate`. Conflicts with `-n` |
| `--traffic-profile` | none | `sine`, `step`, `sawtooth`, `square`, `spike`, `business-hours` or `csv:FILE`, with optional parameters such as `sine:cycles=3,min=0.2`. Needs `--rate`. Conflicts with `--rate-ramp` and `-n` |
| `--fail-on-rate` | none | Percentage, > 0 and <= 100. Exit `1` when the achieved rate is below this share of the target. Needs `--rate` |

See [Load modes](load-modes.md) for the profile parameters and how the achieved rate is measured.

### Autofind

`--autofind` raises the user count step by step to find the highest sustainable load. See
[Load modes](load-modes.md).

| Option | Default | Allowed values and notes |
|---|---|---|
| `--autofind` | off | Turns the mode on |
| `--start-users` | `10` | Users in the first step, >= 1 |
| `--max-users` | `10000` | Must be greater than `--start-users` |
| `--step-multiplier` | `2.0` | Must be greater than `1` |
| `--step-duration` | `30` | Seconds per step, > 0 |
| `--max-p95` | `5.0` | Seconds, > 0. A step fails above this p95 latency. Also how long a step waits for its last answers |
| `--max-error-rate` | `1.0` | Percent, >= 0. A step fails above this error rate |

Without `--autofind`, the other options of this table have no effect. With `--worker` they are an
error.

`--autofind` sends plain GET requests. It rejects `-n`, `-d`, `-u`, `--rate`, `--rate-ramp`,
`--traffic-profile`, `--threshold`, `-m` (other than GET), `-H`, `-b`, `-p`, `-A`, `-C`, `-l`,
`--master` and `--url-file`. The same applies to credentials from the environment variables.

It also rejects the other options that it cannot use: `--scenario`, `--data`, `--data-strategy`,
`--ramp-up`, `--http2`, `--follow-redirects`, `--no-read-body`, `--no-session-cookies`,
`--latency-breakdown`, `--live`, `--csv`, `--html`, `--html-report`, `--baseline`,
`--save-baseline`, `--fail-on`, `--strict-config` and `--compare-format`.

It uses `-c`, `--timeout`, `--max-response-bytes`, `--keepalive`, `-R`, `-v` (for the requests of every step), the think-time options, the TLS options, `--json`,
`--tag` and the export options.

### Request

| Option | Default | Allowed values and notes |
|---|---|---|
| `-m`, `--method` | `GET` | HTTP method, one word, upper-cased |
| `-H`, `--header` | none | `'Name: Value'`, repeatable. `@FILE` reads one header per line. See [Credentials](#credentials) |
| `-b`, `--body` | none | Request body string |
| `-p`, `--post-file` | none | File with the request body. Wins over `-b` |
| `-A`, `--basic-auth` | none | `user:pass`. The password may be empty (`user:`). `@FILE` reads one line |
| `-C`, `--cookie` | none | `name=value`, repeatable, sent on every request. `@FILE` reads one cookie per line |
| `--no-session-cookies` | off | Ignore `Set-Cookie`. By default each virtual user keeps its own cookie jar, and in a `-c` run without `-u` each connection does, also on a `ws://` target |
| `-R`, `--random-param` | off | Add a unique `_cb=<uuid>` query parameter to each request, to bypass caches |

In a `--scenario` run the method and body come from each step, so `-m`, `-b` and `-p` have no effect.
`-H`, `-A` and `-C` apply to all steps.

### Connection and response

See [Protocols](protocols.md).

| Option | Default | Allowed values and notes |
|---|---|---|
| `-k`, `--keepalive` | on | Reuse connections |
| `--no-keepalive` | | Close the connection after each request. The last of the two flags wins |
| `--http2` | off | Needs the `http2` extra. Over `http://` it uses HTTP/2 with prior knowledge (h2c). Refused when `PYWRKR_DENY_PRIVATE_TARGETS` is on |
| `--follow-redirects` | off | Follow 3xx responses instead of measuring them. Custom headers are not sent to another scheme, host or port |
| `--max-response-bytes` | `16777216` | Positive integer. Each [decoded HTTP response body](load-modes.md#skipping-the-response-body) over the limit counts as one `ResponseTooLargeError` |
| `--no-read-body` | off | Release the connection without reading the body. Latency then excludes the body transfer, and the byte count includes only what was read |
| `-l`, `--verify-length` | off | Count responses whose `Content-Length` differs from the first one of the same target, or of the same step in a scenario. They are not counted as errors of the run. A distributed run uses one reference for all workers |

### TLS

See [TLS verification](#tls-verification).

| Option | Default | Allowed values and notes |
|---|---|---|
| `--ssl-verify` | off | Verify server certificates |
| `--ca-bundle` | none | PEM file. Turns verification on |
| `--allow-insecure-credentials` | off | Lab use only. Send credentials over unverified TLS |

### Output

See [Output](output.md).

| Option | Default | Allowed values and notes |
|---|---|---|
| `--json` | none | Write results as JSON to this file |
| `-e`, `--csv` | none | Write a CSV percentile table to this file |
| `-w`, `--html` | off | Also print the results as an HTML table |
| `--html-report` | none | Write an HTML report with charts to this file |
| `--live` | off | Live dashboard. Needs the `tui` extra. Rejected with `--master` |
| `--latency-breakdown` | off | Report latency per phase. With `--http2` only TTFB and transfer are measured |
| `-v`, `--verbosity` | `0` | `0` or `1`: no extra output. `2`: warnings, such as failed assertions. `3`: status code of each request. `4`: method, URL, status, size and latency of each request. Levels 3 and 4 write to stderr |

The directory of every output file must exist. Otherwise pywrkr exits `64` before the run.

With `--url-file` and two or more entries, `--csv` and `--html-report` write one file per endpoint:
`report-1.html`, `report-2.html`, and so on.

### Thresholds and baselines

See [CI](ci.md).

| Option | Default | Allowed values and notes |
|---|---|---|
| `--threshold`, `--th` | none | Expression such as `'p95 < 300ms'` or `'step:login p95 < 200ms'`, repeatable. Exit `2` on a breach. A `step:` rule needs `--scenario` |
| `--baseline` | none | Earlier `--json` file, or a glob whose runs are averaged. With `--url-file`: one file saved by a `--url-file` run, no glob |
| `--save-baseline` | none | Write this run's results for a later `--baseline`. Skipped when the run was interrupted or failed, or an output file could not be written. See [the save rules](ci.md#when-the-save-is-skipped) |
| `--fail-on` | none | Regression rule such as `'p95 > +10%'`, repeatable. Needs `--baseline`. Exit `3` when it fires or cannot be evaluated |
| `--strict-config` | off | Exit `1` instead of warning when the baseline used a different load shape. Needs `--baseline` |
| `--compare-format` | `table` | `table`, `markdown`, `json` |

`--baseline`, `--save-baseline` and `--json` must name different files.

### Metrics export

See [Observability](observability.md).

| Option | Default | Allowed values and notes |
|---|---|---|
| `--tag` | none | `key=value`, repeatable. Added to JSON output and exported metrics |
| `--otel-endpoint` | none | `http://` or `https://` URL of an OTLP/HTTP collector. `/v1/metrics` is added when the URL has no path. Needs the `otel` extra |
| `--prom-remote-write` | none | `http://` or `https://` URL of a Prometheus Pushgateway |
| `--export-interval` | none | Seconds, >= 1. Push snapshots during the run. Needs one of the two endpoints. Rejected for a `ws://` target |

### Scenarios and data

See [Scenarios](scenarios.md).

| Option | Default | Allowed values and notes |
|---|---|---|
| `--scenario` | none | JSON or YAML file with request steps. A `URL` on the command line overrides its `base_url`; only the scheme, host and port are used |
| `--data` | none | `NAME=FILE` (CSV or JSON), repeatable, used as `${NAME.column}`. Needs `--scenario` |
| `--data-strategy` | `loop` | `NAME=STRATEGY`, repeatable: `loop`, `sequential`, `random`, `unique`. Needs `--scenario` |

### Multiple URLs

| Option | Default | Allowed values and notes |
|---|---|---|
| `--url-file` | none | One `[METHOD] URL` per line. Blank lines and `#` comments are ignored. The URLs run one after another with the same settings |

With `--url-file`, a `URL` argument and `-m` have no effect. Outside scenario mode, a line
without a method sends GET. With `--scenario`, the scenario runs against each entry's origin,
the steps supply the request methods, and `base_url` is optional.
`--url-file` conflicts with `--master` and `--autofind`. See [Load modes](load-modes.md).

### Distributed mode

See [Distributed mode](distributed.md).

| Option | Default | Allowed values and notes |
|---|---|---|
| `--master` | off | Coordinate workers. Needs `--expect-workers` and `URL`, also when the scenario has a `base_url` |
| `--expect-workers` | none | Integer >= 1 |
| `--bind` | `0.0.0.0` | Master listen address. A non-loopback address needs a secret |
| `--port` | `9220` | Master listen port, from 1 to 65535 |
| `--worker-wait-timeout` | `300` | Seconds, > 0. How long the master waits for workers. Only with `--master` |
| `--allow-partial` | off | Do not fail the run when some workers returned no results. Only with `--master` |
| `--worker` | none | `HOST:PORT` of the master, with port 1 to 65535. The worker takes its test settings from the master |
| `--worker-secret` | none | Shared secret for master and workers. Required when the master address is not loopback |

`--master` conflicts with `--autofind`, `--url-file` and a `ws://` target.

`--expect-workers`, `--bind`, `--port`, `--worker-wait-timeout` and `--allow-partial` are errors
without `--master`, and `--worker-secret` is an error without `--master` or `--worker`. With
`--worker`, the only other option is `--worker-secret`: a URL or any other option is an error. An
option that repeats its default value is accepted.

### WebSocket

These options apply to `ws://` and `wss://` targets. See [Protocols](protocols.md).

| Option | Default | Allowed values and notes |
|---|---|---|
| `--ws-message` | none | Text to send, repeatable; the messages are cycled. Without it the run connects and listens |
| `--ws-message-interval` | `1.0` | Seconds between sends on one socket, >= 0. `0` sends as fast as possible |
| `--ws-expect-reply` | off | Wait for a reply and report round-trip latency. Needs `--ws-message` |
| `--ws-reply-timeout` | `--timeout` | Seconds, > 0 |
| `--ws-subprotocol` | none | Subprotocol to offer, repeatable |
| `--ws-ping-interval` | off | Seconds, > 0 |
| `--ws-max-message-size` | `4194304` | Bytes, > 0 |
| `--ws-close-timeout` | `5.0` | Seconds, > 0 |
| `--ws-reconnect` | off | Reopen a socket that the server closed |
| `--ws-reconnect-delay` | `1.0` | Seconds to wait before every reconnect, >= 0. `0` reconnects at once |

A `ws://` target rejects `-m` (other than GET), `-b`, `-p`, `-n`, `-C`, `-u`, `-l`, `-R`, `--http2`,
`--latency-breakdown`, `--rate`, `--rate-ramp`, `--traffic-profile`, `--scenario`, `--autofind`,
`--master`, `--max-response-bytes` and `--url-file`. `-H` and `-A` apply to the handshake, and `--follow-redirects` follows
a redirected one.

It also rejects `--export-interval` and `--live`, because metrics are exported once, at the end.
`-t`, `-v`, `--think-time`, `--think-jitter`, `--no-keepalive` and `--no-read-body` have no effect,
so a value other than the default is rejected.

On an HTTP target, every `--ws-*` option is an error, unless it repeats the default value.

## compare

Compare two `--json` result files. See [CI](ci.md).

```bash
pywrkr compare baseline.json current.json --fail-on 'p95 > +10%'
```

| Argument or option | Default | Notes |
|---|---|---|
| `baseline` | required | Result file, or a quoted glob whose runs are averaged |
| `current` | required | Result file |
| `--fail-on` | none | Regression rule, repeatable. Without it the command only prints the deltas |
| `--format` | `table` | `table`, `markdown`, `json` |
| `--strict-config` | off | Exit `1` when the runs used different load shapes |

Exit codes: `0`, `1` (`--strict-config` mismatch), `3`, `64`.

## summary

Render a Markdown report from a result file. The GitHub Action uses it. See [CI](ci.md).

```bash
pywrkr summary results.json --threshold 'p95 < 500ms'
```

| Argument or option | Default | Notes |
|---|---|---|
| `results` | required | File written by `--json`, including `--url-file` and `--autofind` results |
| `--threshold`, `--th` | none | Check again against the results, repeatable |
| `--baseline` | none | File or glob to compare with |
| `--fail-on` | none | Regression rule, repeatable. Needs `--baseline` |
| `--title` | `pywrkr performance report` | Report heading |
| `--target` | none | Target label under the heading |
| `--marker` | off | Add the hidden marker that the GitHub Action uses to find its PR comment |
| `-o`, `--output` | stdout | Write the report to this file |
| `--github-output` | none | Append `key=value` outputs to this file, usually `"$GITHUB_OUTPUT"` |

An `--autofind` result rejects `--threshold`, `--baseline` and `--fail-on`. A `--url-file` result
rejects `--baseline` and `--fail-on`.

An `-o` or `--github-output` file that cannot be written is an error with exit code `64`.

Exit codes: `0`, `2`, `3`, `4` (the results record a failed metrics export), `64`.

## har-import

Convert a browser HAR recording to a scenario or a URL file. See [Importing](importing.md).

```bash
pywrkr har-import recording.har -o scenario.json
```

| Argument or option | Default | Notes |
|---|---|---|
| `har_file` | required | HAR file |
| `-o`, `--output` | stdout | Output file |
| `--format` | `scenario` | `scenario`, `url-file` |
| `--name` | from the HAR file name | Scenario name |
| `--include-static` | off | Keep CSS, JavaScript, images and fonts |
| `--domain` | none | Keep only this host and its subdomains, repeatable. `host:port` also requires the port |
| `--include` | none | Keep only URLs that match this regex, repeatable |
| `--exclude` | none | Drop URLs that match this regex, repeatable |
| `--preserve-headers` | off | Copy recorded request headers. By default only `Content-Type` of POST and PUT is kept |
| `--skip-headers` | none | Also drop this header, repeatable |
| `--keep-header` | none | Keep this header although the skip list drops it, repeatable. Has an effect with `--preserve-headers` |
| `--no-think-time` | off | Do not derive think times from the recorded timing |
| `--think-time-multiplier` | `1.0` | Factor for the derived think times |
| `--assert-status` | off | Assert the recorded status codes, but not a 304 or 206 whose request header is not in the file |

Avoid regex patterns with nested repetition such as `(a+)+`. They can hang the import.

## openapi-import

Create a scenario from an OpenAPI 3.x document. See [Importing](importing.md).

```bash
pywrkr openapi-import http://localhost:8000/openapi.json -o scenario.json
```

| Argument or option | Default | Notes |
|---|---|---|
| `spec` | required | File path or `http(s)` URL |
| `-o`, `--output` | stdout | Output file |
| `--format` | `scenario` | `scenario`, `url-file` |
| `--name` | the spec title | Scenario name |
| `--method` | `GET`, `HEAD` | Method to include, repeatable. Replaces the default list |
| `--include` | none | Keep only paths that match this regex, repeatable |
| `--exclude` | none | Drop paths that match this regex, repeatable |
| `--tag`, `--tag-filter` | none | Keep only operations with this tag, repeatable |
| `--base-url` | from `servers[]` | Override the server URL |
| `--assert-status` | off | Assert each operation's documented success status |
| `--think-time` | none | Think time in seconds for the scenario. `0` writes no pause |
| `--timeout` | `30` | Seconds to fetch a remote spec |
| `--ssl-verify` | off | Verify the spec host's certificate |
| `--ca-bundle` | none | CA bundle for the fetch; turns verification on |
| `--allow-insecure-credentials` | off | Send `user:password@` of an `https` spec URL without verification |

The environment variables for TLS apply to this command too.

## Exit codes

| Code | Meaning |
|---|---|
| `0` | Success |
| `1` | The run failed after it started. See the list below |
| `2` | A `--threshold` was breached (also when its metric was not measured), or `--autofind` found no sustainable load |
| `3` | A `--fail-on` rule fired or could not be evaluated |
| `4` | Only the OpenTelemetry or Prometheus export failed. This includes any streaming push |
| `64` | Invalid command line, or a named file or path is missing or invalid. No request was sent to the target |
| `130` | Interrupted by SIGINT (Ctrl-C) or SIGTERM |

Exit `1` covers these cases:

- Every request failed (connection errors, or HTTP 4xx/5xx that no `assert_status` expects).
  In `--autofind`, every request of every step failed or got no answer.
- A virtual user or connection crashed, on any node.
- An output file could not be written, or the CA bundle stopped working during the run.
- A master got too few workers or results, or a worker lost or never reached its master.
- The achieved rate was below `--fail-on-rate`.
- `--strict-config` found a different load shape.
- The `--baseline` file is missing when the run ends.
- `openapi-import` could not fetch a remote spec, or an import could not write its output.

When several apply, the order is `2`, `3`, `1`, `4`, `0`. So a failed export never hides a result
about the target. `130` wins over all of them.

An interrupted run still prints the report and writes its files, marked `"interrupted": true`.
In-flight requests get 2 seconds to finish. A second Ctrl-C skips that wait. A master tells its
workers to stop and exits `130`. It also exits `130` when a worker reports an interrupt.

In CI, `2` and `3` mean the target did not meet your rules. `64` means you must fix the command.

## Credentials

Other local users can read command-line arguments with `ps`. Put passwords, tokens and session
cookies in a file or an environment variable.

| Option | From a file | From the environment | When both are given |
|---|---|---|---|
| `-A` | `-A @auth.txt`, exactly one `user:pass` line | `PYWRKR_BASIC_AUTH` | `-A` wins |
| `-C` | `-C @cookies.txt`, one `name=value` per line | `PYWRKR_COOKIE`, a Cookie header value such as `a=1; b=2` | any `-C` replaces the variable |
| `-H` | `-H @headers.txt`, one `Name: Value` per line | `PYWRKR_HEADERS`, one `Name: Value` per line | merged; `-H` wins for the same name, ignoring case |

```bash
umask 077
printf 'svc:%s\n' "$SERVICE_PASSWORD" > auth.txt
pywrkr https://api.example.com/ -A @auth.txt --ssl-verify -d 10
```

Rules for files and variables:

- A value is read as a file when it starts with `@` and does not contain `:` (for `-A` and `-H`) or
  `=` (for `-C`). `-A @user:pass` is a literal user name. So a path with that character does not work.
- A file is UTF-8 and at most 64 KiB. Blank lines are skipped. There is no comment syntax.
- pywrkr warns when a credential file is readable by group or others.
- An empty variable counts as unset.
- Header values may not contain CR, LF or NUL.
- Cookie values may not contain control characters (U+0000–U+001F or U+007F–U+009F).
- Header and cookie names must be non-empty HTTP tokens: ASCII letters, digits or
  ``!#$%&'*+-.^_`|~`` (no spaces).
- Error messages name the source and the line, never the value.

The command line reads these variables. The [library API](python-api.md) does not.

A `--master` sends credentials to its workers inside the run configuration, without encryption. See
[Distributed mode](distributed.md).

## TLS verification

pywrkr does not verify server certificates by default, so that you can test servers with
self-signed certificates. An `https://` or `wss://` run without verification prints a `NOTE` on
stderr.

```bash
pywrkr https://api.example.com/ --ssl-verify
pywrkr https://api.example.com/ --ca-bundle /etc/ssl/certs/corporate-ca.pem
```

`--ca-bundle` and `PYWRKR_CA_BUNDLE` turn verification on. `--ca-bundle` wins over
`PYWRKR_SSL_VERIFY=0`. `PYWRKR_CA_BUNDLE` together with `PYWRKR_SSL_VERIFY=0` is an error (exit
`64`). A bundle that cannot be loaded stops the run before the first request, when the run uses TLS.

With verification, pywrkr trusts the CAs of the system. `--ca-bundle` adds the CAs in the file to them.
This is the same for `https://`, `wss://` and `--http2`.

**Credentials need verification.** A run exits `64`, and sends nothing, when all of these are true:

1. The target, or a scenario step, is `https://` or `wss://`. A step whose address starts with
   `${...}` counts too.
2. The run uses `-A`, `-C`, URL userinfo, or a header whose name suggests a credential. Such names
   contain `token`, `key`, `secret`, `pass`, `pwd`, `sig`, `credential`, `session`, `cookie`,
   `csrf`, `xsrf` or `jwt`, or have `auth`, `authorization`, `authentication`, `bearer`, `sid` or
   `otp` as a word. Common names without a secret, such as `Idempotency-Key`, `X-Cache-Key` or
   `X-Author`, do not count. `har-import` uses the same rule for its warning.
3. Verification is off.

Turn verification on to fix it. For a lab target that you trust, use
`--allow-insecure-credentials` or `PYWRKR_ALLOW_INSECURE_CREDENTIALS=1`. pywrkr then prints a
`WARNING`. The check looks at names, not at request bodies.

In distributed mode the master makes this check. Workers use the master's TLS settings, so a CA
bundle path must also exist on each worker.

## Environment variables

pywrkr reads these variables. "Truthy" means `1`, `true` or `yes`.

| Variable | Effect |
|---|---|
| `PYWRKR_SSL_VERIFY` | Truthy turns certificate verification on. `0`, `false`, `no` or empty leave it off. Another value gives a warning and leaves it off |
| `PYWRKR_CA_BUNDLE` | Path to a CA bundle. Turns verification on |
| `PYWRKR_ALLOW_INSECURE_CREDENTIALS` | Truthy allows credentials over unverified TLS |
| `PYWRKR_BASIC_AUTH` | `user:pass`, like `-A` |
| `PYWRKR_COOKIE` | Cookie header value, like `-C` |
| `PYWRKR_HEADERS` | One `Name: Value` per line, like `-H` |
| `PYWRKR_WORKER_SECRET` | Shared secret, like `--worker-secret`. The flag wins |
| `PYWRKR_WORKER_WAIT_TIMEOUT` | Seconds, like `--worker-wait-timeout`. The flag wins. Read by a master |
| `PYWRKR_DENY_PRIVATE_TARGETS` | Truthy refuses connections to addresses that are not public. No flag exists. See below |

`PYWRKR_DENY_PRIVATE_TARGETS` is for hosts that run tests on request. When it is on, pywrkr checks
the address of every HTTP and WebSocket target connection, including after DNS lookup and redirects.
It refuses loopback, private, link-local, carrier-grade NAT and multicast addresses, and IPv6 forms
that wrap them. A refused connection counts as a request error. `0`, `false`, `no`, empty or unset
leave the check off. Any other value is an error (exit `64`; a worker exits `1`). It cannot be used
with `--http2`. A master cannot change it for a worker.

Libraries that pywrkr uses read more variables:

- `HTTP_PROXY`, `HTTPS_PROXY` and `NO_PROXY` apply to the metrics export and to a remote OpenAPI spec
  fetch. They do not apply to the load sent to the target.
- The OpenTelemetry exporter reads its standard `OTEL_EXPORTER_OTLP_*` variables, such as
  `OTEL_EXPORTER_OTLP_HEADERS` for an API key.
