# Protocols

This page describes how pywrkr talks to the target: HTTP/1.1, HTTP/2, redirects and WebSocket. It
also covers the latency breakdown and the private-address guard.

## HTTP/1.1 and connections

pywrkr uses HTTP/1.1 by default, through aiohttp.

- Keep-alive is on. `-k`/`--keepalive` states the default. `--no-keepalive` closes the connection
  after each request. The last flag wins.
- All connections or virtual users of a run share one connection pool. `-c` (default 10) sizes it.
  With `-u`, the pool size is the smaller of `-u` and `-c`. See [load-modes.md](load-modes.md).
- `--timeout` (default 30 seconds) limits one whole request.
- pywrkr does not read `HTTP_PROXY` or `HTTPS_PROXY`. It connects to the target directly.
- For certificate checks on `https://` and `wss://`, see
  [TLS verification](cli-reference.md#tls-verification).

A request that fails below HTTP level is counted in `error_types` under the exception name, for
example `ClientConnectorError`, `ServerDisconnectedError` or `TimeoutError`. A response with status
400 or higher is counted as `HTTP 404` and so on. A status code that is not registered is grouped
as, for example, `HTTP 5xx (unregistered)`.

## HTTP/2

`--http2` switches to an HTTP/2 client (httpx). It needs an extra:

```bash
pip install 'pywrkr[http2]'
pywrkr https://api.example.com/ --http2 -c 100 -d 30
```

Without the extra, pywrkr exits with a usage error.

### Negotiation

| Target | Behaviour |
|--------|-----------|
| `https://` | ALPN decides. A server that offers only HTTP/1.1 is used with HTTP/1.1. |
| `http://` | HTTP/2 with prior knowledge (h2c). There is no fallback. Requests to a server without h2c fail. |

The report shows what was negotiated. JSON output has the counts in `http_versions`. If any response
did not use HTTP/2, the report says so:

```text
======================================================================
  NEGOTIATED PROTOCOL
======================================================================
    HTTP/1.1:         20 (100.0%)

    WARNING: 20 request(s) did not use HTTP/2. The server offered HTTP/1.1;
             these numbers are not HTTP/2 numbers.
```

The merged report of a [distributed run](distributed.md) does not print this block or warning when
all responses used one protocol. Check the `HTTP Versions` line or `http_versions` there.

### Connections and streams

`-c` bounds the number of requests in flight. Under HTTP/2 these are streams, so the number of TCP
connections is usually much lower than `-c`. Keep this in mind when you compare an HTTP/1.1 run with
an HTTP/2 run.

A connection carries as many streams as the server allows, and at most 100. When all are in use,
pywrkr opens another connection. For example, `-c 40` against a server that allows 10 streams uses 4
connections.

Virtual users share a transport and keep separate cookies. When a run starts on `http://` with
`--follow-redirects`, users share one transport per scheme. An HTTPS hop negotiates HTTP/2 or
HTTP/1.1 over TLS. Both pools can keep idle connections open, but a shared semaphore enforces
one `-c` limit on requests in flight across both schemes.

### What the HTTP/2 backend does not do

- It does not measure DNS, TCP or TLS time, and it does not count new and reused connections. See
  [Latency breakdown](#latency-breakdown).
- It reads every response body. `--no-read-body` has no effect with it.
- It has no WebSocket client. A scenario `ws:` step fails with
  `WsUnsupportedBackend: ws: steps require the aiohttp backend`.
- It cannot be used with a `ws://` or `wss://` target.
- It cannot be used with `PYWRKR_DENY_PRIVATE_TARGETS`. pywrkr exits 64.

Its error names differ from those of the default client, for example `ConnectError`, `ReadError`
or `TimeoutError`. Three keys are specific to pywrkr:

| Error key | Meaning |
|-----------|---------|
| `H2StreamSlotError` | The stream accounting of an HTTP/2 connection broke. pywrkr retires the connections. |
| `H2ConnectionError` | A low-level HTTP/2 error on a connection. |
| `UnsendableRequestError` | The client refused to build the request, for example because of a control character in a templated header or path. |

In a distributed run, every worker needs the extra. See
[distributed.md](distributed.md#checks-a-worker-makes).

## Redirects

pywrkr does not follow redirects by default. A `301` or `302` is recorded as that status, and the
latency covers one request.

`--follow-redirects` follows them. Then:

- A whole chain is timed as one request. Intermediate statuses do not appear in `status_codes`.
- The server decides which host receives the later requests.
- The hop limit is that of the client library: 10 by default, 20 with `--http2`. Exceeding it is
  counted as `TooManyRedirects`.
- A redirect to `https` uses `--ssl-verify` and `--ca-bundle` as a direct `https` target does.

### Withheld headers

Your custom headers (`-H`, scenario step headers, and the `Authorization` header from `-A`) are sent
only while the scheme, host and port stay those of the first request. A change from `http` to
`https` counts. From the first hop that changes one of them, pywrkr leaves them off for the rest of
the chain, even if a later hop returns to the first origin.

- `Content-Type` is always kept.
- `-C` cookies follow the same rule. Cookies that a server set are sent to the hosts they belong to.
- A body that a `307` or `308` repeats is still sent to the new host.

The report counts the affected redirects, and JSON has `redirect_headers_withheld` (always present,
0 by default):

```text
  NOTE: 4 redirects left the origin; custom headers were not sent there
```

Metric push with `--prom-remote-write` never follows redirects. Give the final URL.

## WebSocket

A `ws://` or `wss://` target URL switches to WebSocket mode. pywrkr opens `-c` sockets and holds them
for `-d` seconds (default 10). `--ramp-up` spreads the handshakes over that many seconds. It must be
shorter than the duration.

```bash
# One message per second on each of 500 sockets, with round-trip time
pywrkr wss://ws.example.com/feed -c 500 -d 60 \
    --ws-message '{"op":"ping"}' --ws-expect-reply

# Open 1000 sockets over 30 seconds, hold them, count what the server pushes
pywrkr wss://ws.example.com/feed -c 1000 -d 300 --ramp-up 30
```

### Options

| Option | Default | Description |
|--------|---------|-------------|
| `--ws-message TEXT` | none | Text to send. Repeat it to send several messages in turn. Without it, sockets only connect and listen. |
| `--ws-message-interval SECONDS` | `1.0` | Pause between sends on one socket. `0` sends without pause. Must be `>= 0`. |
| `--ws-expect-reply` | off | Wait for one reply to each message and time the round trip. Needs `--ws-message`. |
| `--ws-reply-timeout SECONDS` | value of `--timeout` | How long to wait for that reply. Must be `> 0`. |
| `--ws-subprotocol NAME` | none | Subprotocol to offer. Repeatable. |
| `--ws-ping-interval SECONDS` | off | Send pings at this interval. Must be `> 0`. |
| `--ws-max-message-size BYTES` | `4194304` | Largest accepted message. A larger one is a `ws_transport_error`. Must be `> 0`. |
| `--ws-close-timeout SECONDS` | `5.0` | How long to wait for the server's close frame. Must be `> 0`. |
| `--ws-reconnect` | off | Open a new socket when one ends. |
| `--ws-reconnect-delay SECONDS` | `1.0` | Pause before every reconnect, after a closed socket and after a failed handshake. 0 or more. |

Without `--ws-reconnect`, a closed socket is not replaced. When no socket is left, the run ends
before `-d`.

### Other options with a WebSocket target

- `-H` headers and `-A` credentials are sent with the handshake. `--timeout` limits the handshake.
  See [Credentials](cli-reference.md#credentials) for keeping them off the command line.
- These are rejected: `-m`, `-b`, `-p`, `-n`, `-C`, `-u`, `-R`, `-l`, `--rate`, `--rate-ramp`,
  `--traffic-profile`, `--http2`, `--latency-breakdown`, `--autofind`, `--url-file`, `--scenario`,
  `--max-response-bytes` and `--master`.
- `--export-interval` and `--live` are rejected. Metrics are exported once, at the end.
- `-t`, `-v`, `--think-time`, `--think-jitter`, `--no-keepalive` and `--no-read-body` have no
  effect, so a value other than the default is rejected.
- Each socket keeps its own cookies. A cookie that the server sets in a handshake is sent again when
  that socket reconnects. `--no-session-cookies` ignores `Set-Cookie`.
- A `--ws-*` option on an HTTP target is rejected, unless it repeats the default value.
- `--follow-redirects` follows a redirected handshake. See [Redirects](#redirects). The `Location`
  must be an `http://` or `https://` URL, or a relative one. A `ws://` or `wss://` `Location` fails
  as `ws_NonHttpUrlRedirectClientError`.

Ctrl-C or SIGTERM closes the sockets, prints the report marked `interrupted` and exits 130. Sockets
are closed with a close frame. The time spent closing is not part of the duration. A second signal
stops waiting for the server's close frames.

A handshake that has no answer when the run ends is abandoned. It counts as `unfinished`, not as
opened or failed.

### What the numbers mean

| Run | Latency (percentiles, `--threshold`) | A "request" (`total_requests`, `requests_per_sec`) |
|-----|--------------------------------------|---------------------------------------------------|
| `--ws-expect-reply` | message round-trip time | message sent |
| `--ws-message` without `--ws-expect-reply` | handshake time | message sent |
| no `--ws-message` | handshake time | completed handshake |
| scenario `ws:` steps | connect to expected message | scenario step |

Each successful handshake appears as status `101` in `status_codes`. The percentages in the status
table are relative to `total_requests`, so they can be small in a messaging run. In a run without
messages, a failed handshake is an error but not a request. An `error_rate` threshold can then exceed
100%.

With `--ws-expect-reply`, a socket sends its next message only after the reply to the last one, or
after that reply is given up:

- No reply within `--ws-reply-timeout` is one `ws_reply_timeout` error for that message.
- pywrkr then waits for the late reply, at most one more `--ws-reply-timeout`. A late reply is
  counted in `unexpected_replies` and is not timed.
- After that the reply is treated as lost and the socket sends the next message. A server that stays
  silent therefore gives one error for each message, and at most one message per two timeouts.
- Replies carry no message ID. A reply that comes later than two timeouts can be taken for the reply
  to the next message, so its round-trip time is too short. If replies can be that late, use a longer
  `--ws-reply-timeout`.
- A message that the server sends on its own, such as a greeting, is counted in `unexpected_replies`
  and is not timed if it has arrived when pywrkr sends its next message.
- One that arrives while pywrkr waits for a reply is taken for that reply. The real reply is then
  dropped if it arrives before the next message is sent. If `--ws-message-interval` is shorter than the
  server's response time, it does not, and the round-trip times that follow can be too short as well.
  Use a longer interval for such a server.
- When the run stops, a message in flight gets at most one more second for its reply. Without one it
  is a `ws_reply_timeout` error.

The run exits 1 when no socket could be opened and at least one handshake failed or was unfinished. All other
[exit codes](cli-reference.md#exit-codes) work as in an HTTP run.

### Output

```text
  Connections Opened:  5
  Connections Failed:  0
  Connections Dropped: 0
  Peak Concurrent:     5
  Messages Sent:       30 (10.00/s)
  Messages Received:   30 (10.00/s)
  Bytes Sent:          120.00B
  Bytes Received:      120.00B
  Close Frames Sent:   5
  Close Codes:         1000: 5

  Handshake latency: min 729.29us · mean 887.85us · p50 802.00us · p95 1.13ms · p99 1.13ms · max 1.13ms

  Round-trip latency: min 88.83us · mean 166.37us · p50 160.67us · p95 227.62us · p99 265.71us · max 265.71us

  Latency statistics above measure the message round-trip time.
```

`--json` adds a `websocket` object. All keys are always present. `handshake` and `rtt` are `{}` when
nothing was measured. Times are in seconds.

| Key | Content |
|-----|---------|
| `latency_metric` | `rtt`, `handshake` or `step` |
| `primary_metric` | `messages`, `connections` or `steps` |
| `connections` | `opened`, `failed`, `dropped`, `unfinished` (handshakes without an answer when the run ended), `reconnects`, `peak_concurrent` |
| `messages` | `sent`, `received`, `sent_per_sec`, `received_per_sec`, `bytes_sent`, `bytes_received`, `reply_timeouts`, `unexpected_replies` |
| `handshake`, `rtt` | `count`, `min`, `max`, `mean`, `percentiles` (`p50`, `p75`, `p90`, `p95`, `p99`) |
| `close` | `frames_sent`, `unacknowledged` (no close frame came back), `codes` (count per close code) |

### Error keys

| Key | Meaning |
|-----|---------|
| `ws_handshake_<status>` | The server refused the upgrade with that HTTP status, redirects included. |
| `ws_handshake_timeout` | The handshake exceeded `--timeout`. |
| `ws_<ExceptionName>` | Another handshake failure, for example `ws_ClientConnectorError`. |
| `ws_reply_timeout` | No reply within `--ws-reply-timeout`. |
| `ws_closed_by_peer` | The server closed a socket. |
| `ws_send_<ExceptionName>` | Sending failed. |
| `ws_transport_error` | A protocol or transport error while receiving, including an oversized message. |

A socket that the server closes is one dropped connection and one error, also when a send fails on
it. `ws_send_...` is counted only when no close was read. If the server closes while pywrkr waits for
a late reply, the drop and the close code are recorded and the `ws_reply_timeout` of that message
stays the only error.

### WebSocket steps in scenarios

A scenario can mix HTTP steps and `ws:` steps. See [scenarios.md](scenarios.md) for the syntax. A
redirected handshake in a step fails, unless `--follow-redirects` is set. A failed handshake in a step
is one error, listed under both `ws_handshake_302` and `WSHandshake 302` (for a `302`). Other
step errors include `WSTimeout`, `WsExpect: no message containing '...'` and `ws_closed_by_peer`, when
the server closes the socket during `hold` or before the expected message.

Socket.IO, SockJS, gRPC and server-sent events are not supported.

## Latency breakdown

`--latency-breakdown` splits request time into phases.

```bash
pywrkr http://localhost:8080/ --latency-breakdown -n 200 -c 5
```

```text
======================================================================
  LATENCY BREAKDOWN (averages)
======================================================================
    DNS Lookup:                 n/a
    TCP Connect:            11.70us  (min=0.00us, max=749.21us, p50=0.00us, p95=0.00us)
    TLS Handshake:              n/a
    TTFB:                  204.98us  (min=153.88us, max=489.54us, p50=194.87us, p95=266.25us)
    Transfer:                3.22us  (min=2.54us, max=17.54us, p50=2.96us, p95=4.00us)
    Total:                 219.91us  (min=157.00us, max=1.02ms, p50=197.83us, p95=273.00us)

    New Connections:    5
    Reused Connections: 195
```

| Phase | Measured from and to |
|-------|----------------------|
| DNS Lookup | Name resolution |
| TCP Connect | Opening the connection, excluding DNS lookup and including the TLS handshake on `https://` |
| TLS Handshake | Never measured separately |
| TTFB | Request headers sent to response headers received |
| Transfer | Response headers to the body fully read |
| Total | Sum of the phases above |

Limits:

- The default client reports TCP and TLS as one step. `TLS Handshake` is always `n/a`, and on an
  `https://` target the report adds a note that TCP Connect includes TLS.
- A request on a reused connection records 0 for DNS and connect. The figures are averages over all
  sampled requests.
- A phase that no request measured shows `n/a`.
- A request whose body is not read (`--no-read-body`) has no transfer phase.
- A request that gets no response has no breakdown.
- With `--http2`, only TTFB, Transfer and Total are measured. TTFB then starts when the request
  starts, so it includes any connection setup. The report says connection reuse is not observable.
- `--latency-breakdown` is rejected for a WebSocket target.

JSON output has a `latency_breakdown` object: one entry per phase with `avg`, `min`, `max`, `p50`,
`p95` and `count` (seconds), plus `new_connections` and `reused_connections` where they can be
observed. In JSON, an unmeasured TLS entry stays at `0.0`. The HTML report shows the same table and a
chart. See [output.md](output.md).

## Refusing private addresses

Set `PYWRKR_DENY_PRIVATE_TARGETS` to make pywrkr refuse to connect to any address that is not
globally routable. Use it on a host where someone else chooses the target.

| Value | Effect |
|-------|--------|
| `1`, `true`, `yes` | Guard on |
| `0`, `false`, `no`, empty or unset | Guard off (default) |
| anything else | Usage error, exit 64 (a worker exits 1) |

- The check happens when each target connection opens. It therefore covers IP literals, names that
  resolve differently during the run, and redirects.
- Loopback, private, link-local, multicast and other non-global addresses are refused, including
  IPv4 addresses wrapped in IPv6 forms.
- A refused connection is a `ClientConnectorError` (`ws_ClientConnectorError` for WebSocket) with
  the text `refused non-public address`.
- `--http2` is not supported with the guard.
- It guards target connections only. It does not guard the master/worker connection or metric
  export.
- It is an environment variable so that the owner of the host decides. A master cannot turn it off on
  a worker.
