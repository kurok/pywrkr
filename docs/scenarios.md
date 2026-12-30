# Scenarios

A scenario file describes a multi-step flow that every virtual user replays in a loop. This page is
the complete reference for the file format and for how pywrkr runs it.

```bash
pywrkr http://localhost:8080/ --scenario flow.yaml -u 10 -c 10 -d 60
```

To generate a scenario from a browser recording or an API description, see
[importing.md](importing.md).

## A complete example

```yaml
name: Login and read profile
think_time: 0.5
steps:
  - name: login
    method: POST
    path: /auth/login
    body: {"user": "demo", "pass": "demo"}
    extract:
      token:
        json: "$.access_token"
      session_id:
        header: "X-Session-Id"
  - name: get-profile
    path: /me
    headers:
      Authorization: "Bearer ${token}"
      X-Session: "${session_id}"
    assert_status: 200
    assert_json:
      "$.email": "*"
```

## File format

- A scenario is one JSON or YAML object in a UTF-8 file.
- A `.json` file is read as JSON. A `.yaml` or `.yml` file is read as YAML. Any other extension is
  tried as JSON and then as YAML.
- YAML needs the `yaml` extra: `pip install "pywrkr[yaml]"`.
- A file that cannot be parsed or does not validate stops the run before any request, with exit
  code 64 (see [exit codes](cli-reference.md#exit-codes)).
- Validation messages number the steps from 1, as the report does.

**An unknown key is refused** with exit code 64, because a misspelled `assert_status` would check
nothing and the run would pass. The message names the step and the key, and suggests a close match.
So is a key in the wrong kind of step, such as `hold` in a step without `ws`.

To add a note, use `description`, or a key that starts with `_`, `$`, `#`, `//` or `x-`. pywrkr
ignores these at the top level and in a step. An `x-` key can also hold a YAML anchor that the steps
share.

### Top-level keys

| Key | Default | Meaning |
|-----|---------|---------|
| `steps` | required | A non-empty list of steps. |
| `name` | `Unnamed Scenario` | Shown in the report's `Mode` line. |
| `description` | none | A note. pywrkr does not use it. |
| `base_url` | none | Target host, used when the command line supplies neither a `URL` nor `--url-file`. |
| `think_time` | none | Pause after each step, in seconds. A number, 0 or more; a string is refused. `0` means no pause. |
| `on_extract_failure` | `abort_iteration` | `abort_iteration` or `continue`. See [failure handling](#failure-handling). |
| `on_template_error` | `abort_iteration` | `abort_iteration` or `keep_literal`. |
| `session` | `persistent` | `persistent` or `fresh_per_iteration`. See [sessions and cookies](#sessions-and-cookies). |
| `data` | none | Named [data sets](#data-sets). |

### Step keys

| Key | Default | Meaning |
|-----|---------|---------|
| `path` | required unless `ws` | Path, query and fragment to request. |
| `method` | `GET` | HTTP method, one word. |
| `headers` | none | Object of header names and values (strings). A name may not hold a space. |
| `body` | none | String, object or array of JSON values. |
| `name` | `Step N: METHOD /path` | String. Name in reports and thresholds. `N` starts at 1. Query values show as `<redacted>`. |
| `description` | none | A note. pywrkr does not use it. |
| `think_time` | scenario value | Pause after this step, in seconds (a number, 0 or more). |
| `extract` | none | [Extraction rules](#extraction-and-correlation). |
| `assert_status`, `assert_body_contains`, `assert_body_regex`, `assert_json`, `assert_header`, `assert_max_latency` | none | [Assertions](#assertions). |
| `ws`, `send`, `expect_message_contains`, `hold` | none | [WebSocket step](#websocket-steps). |

Give each step a unique `name`. Two steps with the same name share one row in the per-step report.

A `body` that is an object or array is sent as JSON, with `Content-Type: application/json` added.
A content type that you set yourself, in any casing, is kept. A string `body` is sent as written,
so set `Content-Type` yourself.

In YAML, put quotes around a name that looks like a number (`"404"`) and around a date in a `body`
(`arrival: "2026-12-22"`). Without quotes YAML makes them a number and a date, and pywrkr exits with
code 64 before the first request.

## How a run works

Each virtual user runs the steps in order, then starts again. With `-u N` there are `N` virtual
users. Without `-u`, each of the `-c` connections acts as one virtual user. See
[load-modes.md](load-modes.md).

With `-u`, the connection pool is `min(users, -c)`, and `-c` defaults to 10. Set `-c` to the number
of users, or users wait for a free connection and the wait counts as latency. pywrkr warns about
this.

### Think time

The pause after a step is the first of these that is set:

1. the step's `think_time`
2. the scenario's `think_time`
3. `--think-time`, which **defaults to 1.0 second**

So a scenario with no `think_time` pauses about one second after every step, also without `-u`.
`think_time: 0` is a value: it turns the pause off, and `--think-time` does not replace it.
`--think-jitter` (default 0.5) randomises each pause.

In a distributed run, give the master and the workers the same version. An earlier worker reads
`think_time: 0` as not set.

### Command-line options in scenario mode

| Option | Effect |
|--------|--------|
| `-H`, `-A`, `-C` | Applied to every step, including the `ws:` handshake. `-H` values are not templated. A step header of the same name (same spelling) wins over `-H`. |
| `-m`, `-b`, `-p` | Ignored. Each step has its own method and body. |
| `-n` | Counts steps, not iterations. |
| `-d` | Without `-u`, `-n` or `-d`, a scenario runs for 10 seconds. |
| `--rate` | Limits steps per second across all users. Think time is added on top. |
| `--timeout` | Applies to each step. |
| `-R` | Adds the cache-buster parameter to every HTTP step. |
| `-l` | Compares the `Content-Length` of each step with the first response of the same step (method and path), for all users together. Mismatches are counted in `content_length_errors`, not in `total_errors`. |
| `--autofind` | Refused together with `--scenario`. Autofind sends plain `GET` requests to the URL. |

Redirects are not followed unless you pass `--follow-redirects`.

## Target host rules

With `--url-file`, each entry supplies the target for a separate benchmark of the scenario.
Otherwise, the target is the URL on the command line, with `base_url` as the fallback.

**Only the scheme, host and port of the target are used.** A step `path` is appended to
`scheme://host[:port]`. A path prefix in the URL or in `base_url` (for example `/v1` in
`https://api.example.com/v1`) is not added to the step paths. Put the prefix into each step `path`.

### HTTP step paths

- A path must be empty or start with `/`, `?` or `#`. A full URL is not accepted.
- A literal path that breaks this rule, or holds whitespace or a control character, is refused when
  the file loads.
- A path with `${...}` is checked after substitution. If the result would change the host, for
  example because of a value from a response or a data file, the step is not sent. It counts as one
  `StepPathError`, the iteration ends, and the user continues with the next one. The rendered value
  is not written to the log or the report.

### WebSocket URLs

A `ws:` step has its own absolute URL; `base_url` is not prepended.

- A URL with no placeholder may name any host.
- A URL whose scheme and host are literal, followed by `/`, `?` or `#` before the first `${...}`,
  may also name any host. Example: `wss://ws.example.com/feed?auth=${token}`.
- When a placeholder can change the host or port (`${next}`, `ws://${data.host}/feed`,
  `ws://api.example.com:${port}/`, `ws://api.example.com${path}`), the rendered URL must:
  use `ws` or `wss`; have no user info, backslash, whitespace or control character; and name the
  host of the run's target. Case and a trailing dot are ignored. The port is not checked.
- Otherwise the step counts as a `StepPathError` and no handshake is sent. There is no per-step
  opt-out.

### HTTPS and credentials

A scenario that sends credentials over TLS needs certificate verification. A step header such as
`Authorization`, or any name containing `token`, `session`, `csrf`, `secret` or `cookie`, counts as
a credential. Pass `--ssl-verify`, or the run is refused with exit code 64. See
[TLS verification](cli-reference.md#tls-verification) and
[credentials](cli-reference.md#credentials).

## Assertions

A status check alone lets a test pass while the API returns wrong data. Each HTTP step can check:

| Key | Passes when |
|-----|-------------|
| `assert_status` | The status code equals this integer. |
| `assert_body_contains` | This substring is in the body. |
| `assert_body_regex` | The regex matches in the first 8,192 characters of the body. See [regex limits](#regex-limits). |
| `assert_json` | Every JSONPath exists and equals the expected scalar. `"*"` means "exists, any value". |
| `assert_header` | Each header equals the string, or matches `{regex: "..."}`. The header must be present. |
| `assert_max_latency` | The request took no longer than this: `"500ms"`, `"1.5s"`, `"250us"`. A number without a unit means seconds and logs a warning. |

```yaml
  - name: get-user
    path: /users/42
    assert_status: 200
    assert_body_contains: "email"
    assert_body_regex: '"id":\s*42'
    assert_json:
      "$.id": 42
      "$.email": "*"
    assert_header:
      X-Trace: "abc123"
      Content-Type: {regex: "^application/json"}
    assert_max_latency: 500ms
```

Rules:

- `assert_json` uses the same [JSONPath subset](#json-path-subset) as `extract`. An expected value
  must be a scalar.
- Numbers compare numerically (`42` matches `42.0`). A string matches the value with the same JSON
  spelling (`"42"` matches `42`, `"true"` matches `true`). A boolean does not equal the number 1
  or 0.
- An exact `assert_header` value is exact: `application/json; charset=utf-8` does not match
  `"application/json"`. Use the regex form for a prefix.
- A request with failed assertions counts as one error, however many rules failed. Each failed rule
  gets its own key in the error distribution.
- A failed assertion does not end the iteration. The next step runs.
- A response with status 400 or higher counts as an error (`HTTP 404`), unless `assert_status`
  expects that status. An expected status is a success and still shows in the status code counts.
- Invalid regexes, paths and durations are reported when the file loads.

The error keys name the rule, not the observed value, so they aggregate. Examples:
`AssertStatus: expected 200, got 503`, `AssertBody: 'email' not found`,
`AssertJson: $.id != 42`, `AssertHeader: X-Trace missing`,
`AssertMaxLatency: over 500.0ms`. Run with `-v 2` to log the observed values.

## Extraction and correlation

An `extract` block takes values from a response. Later steps in the same iteration use them as
`${name}`. A name is letters, digits and underscores, and does not start with a digit.

```yaml
    extract:
      token:      { json: "$.access_token" }
      session_id: { header: "X-Session-Id" }
      csrf:       { regex: 'name="csrf" value="([^"]+)"' }
```

Each rule names exactly one source:

| Source | Takes | Notes |
|--------|-------|-------|
| `json` | A value from the JSON body. | A `null` value counts as a failure. |
| `header` | A response header. | The name ignores case. |
| `regex` | Capture group 1 of the first match in the body. | The pattern needs at least one group. See [regex limits](#regex-limits). |

Strings are used as they are. Other JSON values keep their JSON spelling (`true`, not `True`).
Objects and arrays are written back as compact JSON.

Extraction also runs on responses with an error status.

### JSON path subset

`$.a.b[0].c`, `$["quoted key"]` and negative indices are supported. `$` selects the whole document.
The leading `$.` may be omitted. Wildcards, slices, filters and recursive descent are not supported
and are rejected when the file loads. For a key with the name `*`, write `$["*"]`.

### Variable scope

Each virtual user has its own variables. They are cleared at the start of every iteration. Users
never see each other's values.

### Failure handling

| Option | `abort_iteration` (default) | Other value |
|--------|-----------------------------|-------------|
| `on_extract_failure` | A rule that yields nothing skips the rest of the iteration. | `continue`: the next step runs. |
| `on_template_error` | A placeholder that cannot be filled stops the step before it is sent and skips the rest of the iteration. | `keep_literal`: the text `${...}` is sent as written. |

With `abort_iteration` for extraction, a connection error or timeout on a step that has `extract`
also ends the iteration.

A header built from a value is checked for CR, LF and NUL. If it holds one, the step is not sent,
the iteration ends, and the error key is `HeaderInjection: <header name as written in the file>`.

The report counts extraction and template failures as `Extract Failures` and `Template Errors`, and
JSON output has `extract_failures` and `template_errors`. The error distribution has
`ExtractFailure: <var>: <reason>` and `TemplateError: <reason>` keys. One request counts at most
once in `Total Errors`.

## Templates

A placeholder has one of three forms:

| Form | Meaning |
|------|---------|
| `${name}` | A variable set by `extract`. |
| `${dataset.column}` | A column of the current row of a [data set](#data-sets). |
| `${func(args)}` | A [built-in function](#built-in-functions). |

Placeholders work in the step `path`, header names and values, `body` (strings, and keys and values
inside objects and arrays), the `ws` URL and `send`. They do not work in `name`, `base_url`,
assertions, `expect_message_contains` or `-H`.

- Values are inserted as they are. There is no URL or JSON escaping.
- In an object body, a placeholder always produces a string. To send a number, write the body as a
  string: `body: '{"qty": ${randint(1,5)}}'`.
- Text that does not match one of the three forms, such as `$VAR` or `${a.b.c}`, is left as it is.
- There is no way to escape a literal `${name}`, and no arithmetic, conditions or nesting.

## Built-in functions

| Function | Result |
|----------|--------|
| `${uuid()}` | A random UUID4. |
| `${randint(a,b)}` | A random integer from `a` to `b`, both included. |
| `${randstr(n)}` | `n` random ASCII letters and digits, `n` from 1 to 1048576. |
| `${counter()}` | A counter that starts at 1, shared by all users in the run. |
| `${counter(name)}` | A separate counter per name (an identifier). `counter()` is the counter named `default`. |
| `${now()}` | Current UTC time in ISO 8601 form. |
| `${now(unix)}` | Current time as whole seconds since 1970. |

An unknown function or a wrong argument is reported when the file loads. In a
[distributed run](distributed.md), each worker node has its own counters, so values repeat across
nodes.

## Data sets

A data set gives each virtual user different values.

```yaml
data:
  users:
    file: users.csv
    strategy: unique
steps:
  - name: login
    method: POST
    path: /auth/login
    body: {"user": "${users.username}", "pass": "${users.password}"}
```

Each entry under `data` has a `file` and an optional `strategy`. No other keys are allowed. The
data set name must be an identifier.

At the start of every iteration, each user takes one row from every data set.

| Strategy | Behaviour |
|----------|-----------|
| `loop` (default) | Rows in order, then from the start again. |
| `random` | A random row each time. Rows can repeat. |
| `sequential` | Each row once, in order. A user stops when no rows are left. |
| `unique` | As `sequential`, and the run is refused if there are too few rows. |

All users share one position in a data set. When every user has stopped, the run ends, even before
`-d` or `-n` is reached.

The `unique` check runs before the test. It needs one row per virtual user: `-u` users, or without
`-u` the `-c` connections (10 by default), times the number of worker nodes. With `-n` below that
number, `n` users are enough. With `-n` it also needs at least `ceil(n / steps)` rows. In a
distributed run this is counted for each worker's share of `-n` and then added: `-c 1 -n 6` with
2 steps needs 3 rows on one node, but 4 on two workers, because each worker's 3 requests need 2 rows.
In Python, `run()` and `arun()` make the same check and raise `ValueError`.

In a distributed run, the master sends the rows to the workers. `sequential` and `unique` rows are
split into separate slices, one per worker.

### File format

- A file ending in `.json` must hold a list of flat objects, all with the same fields.
- Any other file is read as CSV with a header row. Blank lines are skipped. Quoted values may span
  lines, and a quote inside one is written as `""`. Every row needs as many values as the header. A
  quoted value that is not closed, or has text after its closing quote, is an error (exit code 64).
- All values are strings. JSON values keep their JSON spelling.
- A column name with a space, `.`, `{`, `}`, `(` or `)` cannot be referenced.
- A relative `file` is resolved from the scenario file's directory.
- Rows are held in memory. pywrkr warns above 1,000,000 rows.

### Data sets from the command line

```bash
pywrkr http://localhost:8080/ --scenario flow.yaml --data users=users.csv --data-strategy users=random -u 10 -c 10 -d 30
```

`--data NAME=FILE` adds a data set or replaces one of the same name. The path is relative to the
current directory. Its strategy is `loop` unless you also pass `--data-strategy NAME=...`, even if
the replaced set declared another one. The replaced file is not opened, so it does not have to exist.
`--data-strategy` alone changes the strategy of a set the file declares.

A placeholder for a data set that neither the file nor `--data` declares, or for a column that a
declared set does not have, is reported before the run. With `on_template_error: keep_literal` an
undeclared set is allowed, and the text is sent as written.

## Sessions and cookies

In scenario runs and in `-u` runs, every virtual user has its own cookie jar. `Set-Cookie` from a
response is sent back on that user's later requests, including `ws:` handshakes. A cookie login
needs no `extract` rules.

| Setting | Effect |
|---------|--------|
| default | One jar per user, kept for the whole run. |
| `session: fresh_per_iteration` | The jar is emptied at the start of each iteration. |
| `--no-session-cookies` | `Set-Cookie` is ignored. |

`-C` cookies are sent in every request, with any of these settings. If the server sets a cookie with
the same name as a `-C` cookie, the server's value is sent instead.

When the target host is an IP address, the jar accepts cookies for it, so sessions work against
`127.0.0.1`. A `-c` run without `-u` has one jar per connection and treats IP addresses the same. In a distributed run, a user's cookies stay on its worker node.

## WebSocket steps

A `ws:` step opens a WebSocket on the same session as the HTTP steps, so cookies carry over.

```yaml
  - name: subscribe
    ws: "wss://ws.example.com/feed?auth=${token}"
    send: '{"op": "subscribe", "channel": "orders"}'
    expect_message_contains: '"subscribed"'
    hold: 30s
    extract:
      sid: { json: "$.sid" }
```

| Key | Meaning |
|-----|---------|
| `ws` | The `ws://` or `wss://` URL. See [WebSocket URLs](#websocket-urls). |
| `send` | Text message sent after the connection opens. |
| `expect_message_contains` | Wait for a message that contains this text. All messages are checked. Needs `send`. |
| `hold` | Keep the socket open afterwards: `"30s"`, `"250ms"` or a number of seconds. |

- `method`, `body` and all `assert_*` keys are rejected on a `ws:` step. Use
  `expect_message_contains` to check the reply.
- `headers`, `name`, `think_time` and `extract` work. `extract` reads the matched message, so it
  needs `expect_message_contains`, and `header` rules always fail.
- The step latency covers the handshake, the send and the wait for the expected message. `hold` is
  not included.
- `--timeout` limits the handshake, the send and the wait for the expected message together. Near the
  end of a run the limit is the time left plus 1 second, as for an
  [HTTP request](load-modes.md#duration-mode). A step that runs out of time is counted as failed.
- `--timeout` does not limit `hold`. A `hold` that is still going when the run ends, or is
  interrupted, stops there and the step counts as successful.
- If the server closes the socket during `hold`, the step fails with `ws_closed_by_peer`, also when it
  closes with a normal code such as 1000.
- A failed `ws:` step ends the iteration. Error keys include `WSHandshake 404` with
  `ws_handshake_404`, `WSTimeout` and `WsExpect: no message containing '...'`.
- `ws:` steps do not work with `--http2`.

See [protocols.md](protocols.md) for `ws://` targets without a scenario, and
[`examples/scenario-websocket.json`](../examples/scenario-websocket.json).

## Per-step reporting

The report shows each step separately, because a combined percentile mixes fast and slow steps.

```text
  PER-STEP BREAKDOWN
    Step            Count   Errors      Req/s         p50         p95         p99         Max
    -----------  --------  -------  ---------  ----------  ----------  ----------  ----------
    login               4        0        1.3    909.00us      1.23ms      1.23ms      1.23ms
    get-profile         2        0        0.7    519.00us    525.00us    525.00us    525.00us
```

`--json` output has the same data under `step_stats`: `count` (all attempts), `errors`,
`requests_per_sec`, `error_rate` (percent), `min`, `max`, `mean`, `median`, `stdev`, `p50`, `p75`,
`p90`, `p95`, `p99` (seconds), plus `p99.9` and `p99.99` with 1,000 and 10,000 samples. A step that
never got a response has no latency fields. The HTML report has a table too, and distributed runs
merge the numbers. After 500 distinct names, further steps are grouped as `[other steps]`,
with all their requests, errors and latencies. In a long
run the percentiles of a step are estimates from 10,000 to 80,000 samples; the other values cover
every request.

Set a limit on one step with `--threshold "step:get-profile p95 < 200ms"`. The name must match
exactly. See [ci.md](ci.md) for the metrics and operators.

## Status codes in error keys

The server chooses its status codes, so error keys name only registered codes (Python's
`http.HTTPStatus`): `HTTP 404`, `ws_handshake_401`, `WSHandshake 503`,
`AssertStatus: expected 200, got 500`. Other codes are grouped as `1xx (unregistered)` to
`5xx (unregistered)`, or `other` outside 100 to 599.

The status code distribution (`status_codes` in JSON) counts every code from 100 to 999
separately. Anything else is counted as `other` (key `0` in JSON).

## Regex limits

`assert_body_regex`, the `assert_header` regex form and `extract` `regex` rules run on text the
server chooses. Python's `re` has no timeout, so pywrkr limits the search.

- Only the first 8,192 characters are searched. A match further in does not count.
- On longer text, the result is **undecided** when the cut could change the answer. An undecided
  assertion or extraction fails. This happens with:
  - a lookahead that reads to the end, such as `(?!.*ERROR)` or `(?=[^E]*\Z)`;
  - a backreference, conditional, atomic group, possessive repeat, or a lookahead inside a
    lookbehind;
  - `$`, `\Z` or `\b` in a match that runs up to the cut.
- An `extract` match must also be the same match when 16,384 characters are searched. This catches a
  cut-off value or a greedy pattern such as `src="(.*)"`. It is not a full guarantee: a pattern that
  reads past 16,384 characters can still give a different value than on the whole body.
- A pattern with a repeat inside a repeat, such as `(a+)+`, logs a warning at load time. The check
  does not catch every slow pattern, for example `(a|ab)*` or `\s*\s*$`.

For large JSON responses use `assert_json`, `assert_body_contains` or a `json` extract rule.

## Examples

- [`scenario-correlation.json`](../examples/scenario-correlation.json): tokens and headers
- [`scenario-cookie-session.json`](../examples/scenario-cookie-session.json): cookie login
- [`scenario-data-driven.json`](../examples/scenario-data-driven.json) with
  [`users.csv`](../examples/users.csv): data sets and functions
- [`scenario-websocket.json`](../examples/scenario-websocket.json): HTTP and WebSocket
