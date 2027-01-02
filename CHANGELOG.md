# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [8.0.2] - 2027-01-02

### Fixed

- HTML reports now show the full `p99.99` label on the percentile chart for runs with at least 10,000 latency samples. Earlier reports could clip the final digit. Generate a new report to see the fix. Percentile calculations and saved baselines are unchanged. (#1045)

## [8.0.1] - 2027-01-02

### Fixed

- On narrow screens, the per-step table in new HTML reports scrolls inside its card instead of widening the page. Charts keep their labels readable and scroll horizontally when needed. (#1043)

### Documentation

- The CI guide and wiki now show the same target and threshold rules in the example command and its output. The one-microsecond p99 limit deliberately demonstrates a failure. (#1043)
- Clarified when `--url-file` saves a baseline. A threshold breach alone still allows a save, but if all requests to one endpoint fail, pywrkr skips the whole baseline. Replace your baseline only after exit code 0. (#1043)

## [8.0.0] - 2027-01-01

A correctness release: WebSocket and HTTP/2 runs measure the target and no longer the client, gates and the pytest plugin fail where they passed by mistake, and `openapi-import` and `har-import` write requests that match their source much more closely.

Check before upgrading: several entries are marked **Behaviour change**. The ones most likely to need an edit:

- A response body above 16 MiB is now an error. Raise the limit with `--max-response-bytes` (in Python `max_response_bytes`) if your target sends larger ones.
- Record baselines again for runs with `--ws-expect-reply` or `--http2`, and baselines with step errors from old versions. Their numbers can differ.
- pytest plugin: every test with a `pywrkr` marker now runs its benchmark, also when it does not ask for `pywrkr_result`. Marked tests also fail on a missed `fail_on_rate` and on a crashed connection.
- An empty value for a file or endpoint option, such as `--baseline "$FILE"` with an unset variable, is a usage error (exit code 64).
- In Python, `pywrkr.run()` refuses numbers of the wrong type (`num_requests=10.0`), and a run with a URL and only `num_requests` no longer stops after 10 seconds.
- Distributed runs: install the same version on all nodes. A worker refuses to send credentials over TLS that is not verified, as a single run does.
- A new `openapi-import` of the same document can have other values. Compare the files before you replace them.
- Jenkins with the Terraform stacks: apply the new task definitions before you use the new pipeline scripts. Older logs, where a marker is not on a line of its own, are refused.

### Added

- `--max-response-bytes` and `max_response_bytes` limit the decoded body of each HTTP response, 16 MiB by default. A larger one counts once as `ResponseTooLargeError`. A body had no limit, so one large or compressed response could use up the memory. **Behaviour change:** responses above 16 MiB were a success. (#884)

### Fixed

- The HTML report now shows `n/a` for mean, p95 and p99 latency when a run recorded no latency samples. It previously showed `0.00us`, the same as a measured zero. (#983)
- With `--http2`, an answer that had arrived could wait for the next data on its connection when other requests were in progress. Latencies were then too high, and a run did not keep `-c` requests in progress. A request body of more than 64 KB could stop in the same way until another request was answered. **Behaviour change:** latencies with `--http2` can be lower than in older baselines. (#1038)
- A scenario's `ws` step with an `https://` URL uses the TLS settings of the run (`--ssl-verify`, `--ca-bundle`) also when the base URL is `http://`, as a `wss://` step does. It always verified against the system's certificates. (#995)
- Cancelling `run_websocket_benchmark()` ends all tasks of the run before its sessions are closed. Four helper tasks were still running then. (#990)
- pytest plugin: a marked test fails, and the summary shows `FAIL`, also when the rate is below `fail_on_rate` or a connection or virtual user crashed. Both passed, although `exit_code` was 1. (#989)
- pytest plugin: `pywrkr_duration` no longer ends a benchmark that sets `num_requests` and no `duration` before all its requests are sent. With `rate_ramp` or `traffic_profile`, which need a duration, such a benchmark now has to set one. (#994)
- A `--threshold` value that is too large for a number (over about 300 digits) is a usage error before the run. It was read as infinity, so the threshold always passed and `--json` failed after the run. (#991)
- `rate_limit_waits` is also in `Result.to_dict()` of `pywrkr.run()` and `pywrkr.arun()`, and in each endpoint of a `--url-file` result, when the run has a `rate`. Only the `--json` file of a single run had it. (#992)
- `--otel-endpoint` and `--prom-remote-write` with port 0 are a usage error before the run, not a failed export after it. (#997)
- `pywrkr.run()` and `pywrkr.arun()` raise a `ValueError` before the run for a number of the wrong type: text, `True` or `False`, and a fraction or float for `connections`, `users`, `threads` or `num_requests`. `num_requests=10.0` worked until now; write `10`. (#998)
- `--basic-auth` (`-A`) and `basic_auth` refuse CR, LF and NUL, as `-H`, `-A @FILE` and `PYWRKR_BASIC_AUTH` do, and the log shows other control characters in the user name escaped. A line break in the name could forge a log line. (#999)
- An empty value for `--scenario`, `--post-file`, `--json`, `--csv`, `--html-report`, `--baseline`, `--save-baseline`, `--otel-endpoint` or `--prom-remote-write`, for example from an unset variable in a CI script, is a usage error (exit 64) before the run. The option was ignored, so a report or a gate was missing without a message. This also applies to `--baseline`, `--output` and `--github-output` of `pywrkr summary`, and to `--output` of `har-import` and `openapi-import`. (#996)
- With a traffic profile of your own that does not name its breakpoints, the rate limiter also looks for a change to or from a rate of 0 in the last step of the run. A phase that started there was lost, and one that ended there went on to the end of the run. The load before a pause shorter than about 20 ms is not lost either. (#988)
- `openapi-import` preserves `const: null` on nullable JSON body properties in OpenAPI 3.1. A property with `type: [string, "null"]` previously got the string `"string"` instead of `null`. (#1000)
- With `--ws-expect-reply`, a message that the server sent on its own and that has arrived when the next `--ws-message` is sent, such as a greeting on connect, is counted in `unexpected_replies` and no longer taken for the reply. Every round trip after it came out near zero, so a latency threshold could pass on a slow server. A close that has arrived by then ends the socket without a further message. **Behaviour change:** round-trip times against such a server are higher than in older baselines, and a server that closes after its reply gives fewer requests, so a higher `error_rate`. (#963)
- With `--http2` and `-c` above the stream limit of one connection (the server's limit, at most 100), pywrkr opens more connections. The surplus requests waited inside the client, so the run never reached `-c` and the wait was reported as the target's latency. A server that announces no limit, such as Node.js, got one request at a time. A limit that the server lowers later is now kept too, where requests failed with `LocalProtocolError`. The `http2` extra needs httpcore 1.0.3 or later. **Behaviour change:** such runs send more load and report lower latencies than older baselines. (#964)
- `openapi-import` of a spec without `servers` from a URL writes the host of that URL as `base_url`, as documented. It was missing, and `--format url-file` refused the spec. (#967)
- `openapi-import` uses the `servers` of an operation or a path item, which were ignored without a note. Their path is in the step, and a URL file gets their host. A scenario has one host, so the report names the operations of another one. (#970)
- `openapi-import` no longer reads unquoted YAML values such as `NO`, `on`, `12:30`, `1_000` and `007` as booleans and numbers, which sent `false`, `true`, `750`, `1000` and `7`. They stay the text that is written, as OpenAPI requires. **Behaviour change:** write an example number in plain decimal digits, because `1_000` and `0x1F` are text now. (#968)
- `openapi-import` uses `default`, `example`, `examples`, `enum` and `const` next to a schema `$ref` in OpenAPI 3.1, as FastAPI writes them. The value of the referenced schema was used instead, or the parameter was reported as missing. In 3.0 they are still ignored, as that version requires. **Behaviour change:** a new import of the same 3.1 document can have other values. (#969)
- `openapi-import` no longer writes a header parameter that has the name of the auth header, in any case. It replaced the `${...}` credential or added a second header next to it. (#971)
- `har-import --preserve-headers` no longer keeps `Transfer-Encoding`. The replayed request announced chunks and sent a plain body, so the server waited or answered 400. `Keep-Alive`, `Proxy-Connection`, `TE`, `Trailer` and `Upgrade`, which also belong to the recorded connection, are dropped too. `--keep-header` still keeps any of them. (#972)
- A step whose errors are not in the results file of a run with errors, as in files of old versions, has no `error_rate` instead of 0%. A `--threshold` on it is `not measured` (exit code 2) and a `--fail-on` rule is `UNKNOWN` (exit code 3), where both could pass. **Behaviour change:** record such baselines again. (#979)
- pytest plugin: a test with a `pywrkr` marker that starts no benchmark itself, for example because `pywrkr_result` is not in its signature, now runs the one of its marker after the test body. It passed without sending a request. **Behaviour change:** such a test now puts load on the target and can fail. This includes every test in a marked class or module. (#980)
- pytest plugin: when a plugin such as pytest-rerunfailures runs a test again, a breached threshold of the first attempt no longer fails a later attempt that passes. (#981)
- Distributed runs with `--export-interval`: when a worker sent two reports between two snapshots of the master, the first one was dropped, so rates were too low and a latency spike could vanish. Both now count in the next snapshot. (#985)
- The Jenkins HTML report writes a transfer rate below 1 KB/s with two decimals, like the others. It had up to 15. (#984)
- `-b` and `-A` send bytes that are not UTF-8, such as a Latin-1 `é`, as they were given. `-b` ended in a traceback, and `-A` stopped every worker. (#965)
- pytest plugin: Ctrl-C or `pytest.exit()` in a test body ends the session also after a breached threshold. It was replaced by the breach, and the next test started. The breach itself is then not reported. (#982)
- Distributed runs of a `ScenarioStep` built in Python with a `StepAssertions` object: the workers check its `status` and `body_contains`, and apply the flags of its regular expressions, such as `re.IGNORECASE`. They skipped these, so a failing run could pass. (#986)
- `har-import` keeps a recorded JSON body as text when an object would change it: decimals with more digits than a float holds, numbers such as `1e400`, and repeated keys. They were rounded, written as `Infinity` or dropped. (#978)
- `openapi-import` follows a `$ref` in `components.securitySchemes`. Such a scheme gave no auth header and was reported as `unknown`. (#977)
- A second Ctrl-C or `SIGTERM` while an interrupted run is ending no longer kills the process by the signal, sometimes with a traceback. The exit code is 130, as documented. (#966)
- `openapi-import` uses the example of a parameter that is described by `content`, and writes it as JSON for a JSON media type. A required one became a placeholder, and an optional one was left out. (#973)
- `openapi-import` adds an object's own `properties` when its schema also has `allOf`, `anyOf` or `oneOf`. Only those of the first option were written, without a note. (#974)
- `openapi-import` fills nested optional models (`anyOf: [model, null]`) as deep as others. From the fifth model on, values were missing. (#975)
- `openapi-import` reports a required JSON request body for which the spec gives neither a value nor a type. The step had no body and the report was silent. (#976)
- `pywrkr.run()` and `pywrkr.arun()` with a URL and only `num_requests` send all requests, as the command line does. They stopped after the default duration of 10 seconds. (#889)
- `pywrkr.run(cfg, thresholds=[])` and `pywrkr.arun(cfg, thresholds=[])` run without the thresholds of the `Config`, as documented. They were still judged. (#993)
- An explicit `ssl_config`, such as `SSLConfig(verify=False)`, takes precedence over `PYWRKR_SSL_VERIFY` and `PYWRKR_CA_BUNDLE`. (#901)
- A baseline is not saved when the run misses its `--fail-on-rate` floor, so a good baseline is not replaced. This applies to each endpoint of a `--url-file` too. (#890)
- Durations and transfer rates are compared and saved with full precision. A run of 2.0004 seconds passed a limit of two seconds. (#951)
- `pywrkr compare --fail-on` refuses an unknown field of a step and a limit that is too large for a number. A baseline without a measurement no longer hides the numbers of the other baselines in a glob. (#902)
- Baselines of old versions: a file with requests but without an error count makes the error rate unknown, and an idle one counts as no errors. The pooled rate was wrong, so a gate could pass. (#950)
- The totals of a `--url-file` result in CI leave out a count or rate that an endpoint did not measure. Unknown errors were taken for none. (#960)
- `pywrkr summary` refuses malformed `config`, `config.duration` and `export_errors` fields and names them. (#903)
- A `--url-file` run that is interrupted while an endpoint is reported ends with exit code 130. (#891)
- The requests of the last second before an interruption are in the throughput timeline, and the dashboard shows the duration of a `-u` run that sets none. (#907)
- The send span of a rate-limited run leaves out requests that were never sent, so the rate is no longer too low. (#886)
- A traffic profile of your own that falls to 0 within a time step sends the right number of requests there. (#899)
- Traffic profiles: blank lines in front of the CSV header are skipped, and a broken record is refused with its line number. (#898)
- Cancelling `pywrkr.arun()` stops all tasks of the run before its connections are closed. (#885)
- Starting or closing the live metrics exporter twice no longer sends the last snapshot twice. (#897)
- Prometheus: a tag whose name ends in a line break is left out. It split each metric into two lines. (#883)
- HTML report: a slice of almost 100% stays visible in a donut chart, and small values on an axis have different labels. (#893)
- Negative durations, as in a comparison, have a fitting unit. (#910)
- `--follow-redirects` with `--http2` from `http://` to `https://` also works when the HTTPS server has only HTTP/1.1. (#896)
- WebSockets: a broken pipe or another send error counts as a dropped connection or failed step. It could end the worker. (#888)
- WebSockets: a send that fails while the reader fails too is counted, once. (#908)
- WebSockets: a socket that is connected at the moment the run stops is closed. (#887)
- Scenario `ws:` steps: each failure is counted once, under its real cause, and a read error while the step holds the socket no longer ends the worker. (#895, #948)
- Scenario `ws:` steps: the reader of a socket ends also when closing the socket is cancelled. (#894)
- Scenarios: a header name that is not valid after its variables are filled in makes the step fail. It ended the worker. (#882)
- Scenarios: `body_contains` with an empty text is checked and not ignored. (#909)
- Scenarios: numbers extracted from a JSON response keep their spelling in the next request. `9007199254740993.0` was rounded and `1e400` became `inf`. (#956)
- Scenarios with `--url-file` need no further URL. TLS options are checked against the entries of the file, not against a `base_url` or URL that the run does not use. (#961, #962)
- Data files: a CSV row with only empty fields is kept, and blank lines in front of the header are skipped. (#874, #953)
- Data files: JSON numbers keep their spelling, for example large IDs and decimal amounts. (#952)
- Data files: a row is used only when an iteration can start with it. Rows were lost at the end of a run and when another data set was empty. (#900)
- pytest plugin: a relative target that contains a URL, as in `/login?next=https://example.com`, is joined to the base URL. (#904)
- `openapi-import` follows references to array entries and references with percent-encoded characters. (#871, #911)
- `openapi-import` uses `const` values that are arrays or objects. (#955)
- `openapi-import` keeps a required query or header parameter whose example is `null`. It uses the next usable value, or a placeholder that the report names. (#905)
- `openapi-import` no longer takes a media type such as `multipart/form-data; boundary=json` for JSON. (#954)
- `openapi-import` no longer needs very long for schemas that share many parts. (#880)
- `har-import` joins repeated headers that hold a list, such as `If-None-Match`. Only the last one was kept. (#958)
- `har-import` counts the pause between two requests correctly when a request between them is left out. (#957)
- Distributed runs: malformed settings are refused by the worker before it starts, and a worker cannot report a send span longer than the run. (#892)
- Distributed runs: the master limits the size of the statistics that it accepts from a worker. (#879)
- GitHub Action: the check of output paths reads combined short options such as `-e=out.csv` as the command line does. (#906)
- Jenkins: the run markers count only on a line of their own, both while waiting for a run and when reading its results. **Behaviour change:** apply the new Terraform task definitions first. (#906, #949)
- Jenkins: a `TARGET_URL` with a malformed IPv6 address is refused with a message and not with a traceback. (#1001)

### Security

- Credentials are also found when a URL has only a password, and in the `ws:` steps of a scenario. Such a run now needs verified TLS, or `--allow-insecure-credentials`. (#875)
- Distributed runs: a worker checks this too, before it sends anything. The master no longer sends the URLs of the metrics exporters, which can hold credentials, to the workers. (#878)
- An empty `--ca-bundle` is a usage error. Verification could stay off without a message. (#876)
- `openapi-import` leaves out a user name and password in a server URL, and refuses header values that are not valid. (#881)
- Cookies from Python and from a distributed master are checked as on the command line, so a malformed one cannot change the header. (#877)

## [7.0.0] - 2026-12-23

A reliability release: results, thresholds and exit codes are right in many cases where a run could pass without its check or fail by chance, distributed runs keep the load and the statistics of a single run, and input that cannot work is refused before the first request.

Check before upgrading: many entries are marked **Behaviour change**. The ones most likely to need an edit:

- Scenario files with an unknown key are refused with exit code 64, as are options that the chosen mode does not use, and a `--live` with `--master`.
- Gates can fail that passed before: a failed `extract` rule counts in the `error_rate` of its step, `-n 1 --rate` runs are judged against their rate, and `==` in a threshold is exact.
- In the GitHub Action, `fail-on` without a `baseline` is a usage error.
- In Python, `pywrkr.run()` raises `ValueError` for combinations that the command line refuses, and `Result.exit_code` is 1 below the `fail_on_rate` floor.
- Baselines of `wss:` steps, step percentiles above 10,000 requests and p99.9 can differ. Record them again.
- The multi-region Terraform stack no longer has the variable `confirm_production`.

### Fixed

- A scenario `ws:` step that was still waiting when the run ended was not counted, so a run against a dead feed could pass. It now has the time limit of an HTTP step and counts as a request and an error. **Behaviour change:** `--timeout` now limits the handshake, the send and the wait for the expected message together, not each one. (#693)
- A finished scenario `ws:` step was lost when the server did not answer the close before the run ended, and a large `send` to a server that does not read could hang a `-n` run. Both are now counted. (#693)
- Every `wss:` scenario step built a new TLS context, which cut throughput about 5 times and inflated the latency. A run now builds one. **Behaviour change:** latencies of `wss:` steps are lower than in older baselines. (#695)
- Load options and traffic profile parameters that are NaN, infinite or too large for a number are refused before the run, with exit code 64 (`ValueError` in the library, also from `run_autofind()`). `-d nan` never ended, and `step:nan` passed without a request. **Behaviour change:** `--max-p95 inf` and `--max-error-rate inf` no longer turn a gate off; use a large number. (#591)
- `pywrkr.run()` and `pywrkr.arun()` raise `ValueError` when `users` is combined with `num_requests`, as the command line does. The request count was ignored and more load was sent. **Behaviour change:** remove `num_requests` from such a call. (#592)
- `Result.exit_code` is 1 when the run misses the `fail_on_rate` floor, as on the command line. It was 0. **Behaviour change:** a Python gate on `exit_code` can now fail for a run that carried too little load. (#593)
- `--port` and the port in `--worker` must be from 1 to 65535. Another value exits with 64 instead of a traceback. **Behaviour change:** `--master --port 0` is refused, because the workers could not learn the port it chose. (#594)
- p99.9 no longer selects one rank too high at some sample counts, such as 1,000 and 2,000, so one slow request in 1,000 does not fail a p99.9 gate. **Behaviour change:** p99.9 can be lower than in earlier versions. (#595)
- `--json` files keep the full precision of latencies, percentiles, step metrics and request rates, so `pywrkr summary` gives the same threshold verdict as the live run. **Behaviour change:** the numbers can be longer, and a run of only a few requests per second can differ slightly from the rounded rate in an older baseline; record such a baseline again. (#596)
- `--fail-on` and `--threshold` compare exact decimal values, so a change of exactly +10% does not fire `p95 > +10%`, and 7 errors in 100 requests pass `error_rate <= 7%`. **Behaviour change:** `==` no longer allows a small tolerance. (#597)
- The results of a `-u` run record `-c` as `pool_size` in `config`, so a comparison notices a different pool, and the comparison JSON reports `exit_code` 1 when `--strict-config` fails. Baselines without the key still compare cleanly. (#598)
- `assert_json` compares integers exactly. **Behaviour change:** two different IDs above 2^53 no longer match. (#599)
- The GitHub Action stops with exit code 64 before any request when `args` has a quoting error. It dropped all of `args` and ran the benchmark with the default load. **Behaviour change:** an empty quoted value in `args` is passed to pywrkr instead of being dropped. (#600)
- The GitHub Action publishes only results that the current run wrote. A run without results, for example with a bad option in `args`, could report the file of an earlier run. **Behaviour change:** such a step fails also with `soft-fail`, keeps the earlier file and leaves the `results-file` output empty. (#601)
- `har-import` puts each recorded pause on the step before it, so the next request starts at the recorded time, and keeps path parameters such as `;color=red`. The pause ran after the wrong request. The credentials warning covers path parameters such as `;jsessionid=...`. **Behaviour change:** import a recording again to correct its timing; the last step has no pause. (#602)
- `openapi-import` lets an operation's parameter override the path-level one with the same name and location. Both were written, so the request had the wrong path value and a duplicate query parameter. (#603)
- `openapi-import` writes number, boolean and string examples of a JSON request body as JSON, and keeps the declared content type, such as `application/merge-patch+json`. A number or boolean gave a scenario that did not load, and a string was sent without quotes. `null` is sent only when the schema allows it, and an unquoted YAML date no longer stops the import. **Behaviour change:** steps with a body have a `Content-Type` header from the spec. (#604)
- A distributed run with a `unique` data set checks the rows that each worker needs for its share of `-n`. A run with too few rows sent fewer requests than asked and exited with 0. **Behaviour change:** such a run is refused with exit code 64, and `run_master()` raises `ValueError`. (#605)
- The multi-region master task has no health check on its coordination port any more. The master closes that port when all workers have joined, so ECS could replace a healthy master during the test. (#606)
- A `--url-file` run no longer replaces the `--save-baseline` file when a report such as `--json` or `--html-report` cannot be written. (#607)
- `--verify-length` compares each response with the first one of the whole run, not of each connection, so differences between connections are counted. In a scenario each step path has its own reference. **Behaviour change:** `content_length_errors` can be higher with several connections, and lower in scenarios whose steps return different lengths. (#608)
- A placeholder in the `send` of a `ws:` step that cannot be filled follows `on_template_error`, as in a path or header. It crashed the virtual user, which then sent nothing for the rest of the run. (#609)
- A scenario header whose name or value is not a string, such as an unquoted number in YAML, is refused at load with exit code 64 and a message that names the step. It ended in a traceback. (#610)
- `pywrkr summary` exits with 64 for a `--url-file` result with a malformed endpoint, and fails every requested threshold when the file has no endpoints. The thresholds were skipped. **Behaviour change:** such files no longer pass a gate. (#611)
- A `ws:` step fails when the server closes the socket during `hold`. The step passed its threshold and the next step ran. **Behaviour change:** the step counts in its `error_rate` and ends the iteration, also when the server closes normally; use a `hold` shorter than the time the server keeps the socket open. (#612)
- `rps_per_second` and the timelines count every scenario step, including `ws:` steps and steps that could not be sent. The sum was lower than `total_requests`. (#613)
- With `--ws-expect-reply`, every message ends as a reply or an error. After the first reply timeout, later messages were counted as requests but not checked, so a server that went silent could pass an `error_rate` threshold, and one skipped reply could cause a series of false timeouts. The socket now waits at most one more `--ws-reply-timeout` for the late reply, then sends the next message. **Behaviour change:** runs against slow or silent servers send fewer messages and can report a higher error rate, and a message in flight when the run stops gets at most one more second for its reply. (#614)
- The multi-region Jenkins `RATE` parameter and the Terraform `rate` variables are described as the total per region, shared by the workers. They said "per worker", so a test could send only a part of the intended load. (#615)
- The single-region Jenkins pipeline cleans its workspace without asking for a second executor. The build could wait for ever on a server with one executor. (#616)
- A long distributed scenario run could exceed the 256 MiB message limit, and the master then lost the results of every worker. The latencies of each step are now sampled, so the size of a result no longer grows with the length of the run. **Behaviour change:** step percentiles are estimates above 10,000 requests per connection and step, and `rps_timeline` is summed per second or longer above 100,000 entries. (#696)
- A master could refuse a valid worker result of more than 100,000 requests as malformed. (#696)
- Above 100,000 requests, the minimum and maximum latency and the connection counts of `--latency-breakdown` came from a random sample, so a `max_latency` threshold passed or failed by chance. They now cover every request, as do the mean and the standard deviation. **Behaviour change:** histogram counts are scaled to all requests and labelled as estimates, and the counts in `latency_breakdown` and `websocket` are real totals. (#697)
- A `square` traffic profile no longer hangs the whole process when a phase boundary rounds to the current clock value. The run then ignored its duration and Ctrl-C. (#646)
- `pywrkr.run()`, `pywrkr.arun()` and a distributed worker raise `ValueError` for a `Scenario` without steps. The run never ended, because the empty iteration repeated without a pause. (#652)
- `hold` and `assert_max_latency` of a scenario step must be finite. With `hold: .inf` a `-n` run never ended, and `assert_max_latency: .nan` or `.inf` could never fail. Such a file is refused at load with exit code 64, and a step built in Python raises `ValueError`. (#657)
- With `--http2`, `-c` limits the requests in flight across all virtual users, as documented. It limited only the TCP connections, so four users with `-c 1` sent four requests at once. **Behaviour change:** a `-u` run with more users than `-c` can send less load than before; raise `-c` for more. The wait for a free slot counts in the latency and in `--timeout`. (#649)
- With `--rate`, the workers of a distributed run take turns and together follow the schedule of a single run, also with a ramp or a traffic profile. Every worker sent its first request at once, so four workers sent four requests in the first second of `--rate 1`, and a short `-n` run could fail `--fail-on-rate` on a fast target. **Behaviour change:** a very short run at a low rate sends fewer requests, and some workers may send none. (#658)
- A distributed `-n` run in which a worker sends only one request, or none, is judged against its `--rate`. The `--fail-on-rate` floor and `rate_verdict` were skipped for the whole cluster. **Behaviour change:** such a run can now fail the floor, and `-n 1 --rate` also reports a rate verdict. (#659)
- A timed run with `--rate` is measured over its whole `-d`, also when the last request goes out early. With `--rate 1 -d 1` against a fast target the run ended after a few milliseconds, reported about 70 requests per second and passed `rps > 10`. **Behaviour change:** such a run now lasts the full `-d` and reports a lower throughput. (#647)
- The target rate of a `csv` or `step` traffic profile is exact, so `--fail-on-rate` and the shortfall warning use the load that the profile asks for. A short burst in a long run could be missed, which turned the check off, and a run that met a `step` profile exactly could fail a 100% floor. **Behaviour change:** a run that passed because its burst was missed can now fail. (#656)
- A flat-rate run that ends because `num_requests` is reached is judged over the time it was sending, not over the whole `duration`. From Python, `num_requests=2, rate=5` was compared with the default duration of 10 seconds and failed `fail_on_rate`. (#655)
- Both Terraform stacks and the single-region Jenkins pipeline refuse a negative `rate`. The master command leaves out `--rate` for such a value, so the load test ran without a limit. Only 0 means unlimited. (#651)
- A test that asks for `pywrkr_bench` with `request.getfixturevalue()` is skipped without `--pywrkr-run`, like every other benchmark. It started real load in a normal test run. (#668)
- A failed `extract` rule counts as an error of its scenario step, so a `step:<name> error_rate` threshold sees it. It counted only in the total, and a login step without its token passed the threshold. **Behaviour change:** such a threshold can now fail with exit code 2. (#650)
- The Jenkins pipelines could report the results and exit code of an earlier build's master that finished in the same time window. Each build now sets a Terraform `run_id`, the master prints it after the results, and the pipelines wait for and read only the log stream that has it. `extract_results.py` has a new `--run-id` option. (#662)
- `pywrkr.run()` and `arun()` accepted `rate_ramp`, `fail_on_rate` or a `traffic_profile` without a `rate` and ignored them. They now raise `ValueError` before the run for these, for a ramp or profile without a duration, for a profile together with `rate_ramp`, and for a `fail_on_rate` outside (0, 100], as the command line does. (#654)
- `pywrkr.run()` and `arun()` refuse a `unique` data set with too few rows for the run, as the command line does. They stopped when the rows were used up, sent a part of the requested load and returned exit code 0. (#653)
- In a run with a duration, a `--timeout` below 0.1 seconds was raised to 0.1 seconds, so a slow response counted as a success there and as a timeout with `-n`. The configured timeout is now the upper limit in every mode. (#648)
- Cancelling a run that streams its metrics left the exporter's two tasks on the caller's event loop, and they kept sending snapshots of a run that no longer existed. The exporter now stops with its run, also during the ramp-up of virtual users and during the final flush. (#665)
- `--csv` and `--html-report` could replace the `--baseline` file, the `--save-baseline` or `--json` file, or each other, and the run still exited 0. pywrkr now compares the final names before the run, including the numbered ones that `--url-file` gives each endpoint, and exits 64. `run_multi_url()` raises `ValueError`. (#669)
- The GitHub Action could write its Markdown report over the JSON results, a baseline or the HTML report and still succeed. The check before the benchmark now covers `summary-file` and `html-report`, and `--csv` and `--html-report` in `args`. Two equal files stop the step with exit 64, before any request. (#670)
- `pywrkr summary` could print "all checks green" for a results file with a negative error count, without a request count, or with a `schema_version` that this version does not know. It now exits 64 and writes no report and no outputs. `compare` and `--baseline` refuse negative and fractional counters and schema versions below 1 too. (#672)
- Release workflows: a tag that does not match the version in `pyproject.toml` stopped only the GitHub release. The PyPI upload and the container images went on under the wrong version. Each of the three workflows now makes the same check first, and an alias such as `v2` starts none of them. (#684)
- Distributed runs with `-u`: the merged report gave the users of one worker and used the connection pool as the concurrency, so requests per user were too high and `--strict-config` accepted different loads. Users are now the sum over the workers that reported, and `pool_size` holds the pool. (#660)
- `--verify-length` in a distributed run: each worker compared responses only with its own first one, so a difference between workers was not counted. The workers now send the lengths they saw, and the master counts every response against one reference per target. (#661)
- `--latency-breakdown`: the DNS lookup was also part of TCP Connect, so a slow resolver looked like a slow connection and the total was too high. TCP Connect no longer includes the lookup. (#663)
- `--export-interval`: a request that timed out or lost its connection counted as a request and an error of the interval, but its latency was missing there. Interval latency looked better during failures. It now includes those requests, as the end-of-run numbers do. (#664)
- `--http2`: with `-C`, the cookies that the server set were never sent, and the `-C` cookies were lost at a redirect. With `--no-session-cookies`, a redirect still sent the cookie that the response before it had set. All three now work as with HTTP/1.1. (#666)
- WebSocket runs: a handshake without an answer when the run ended kept the run waiting for up to `--timeout`, and a socket that opened after the end was counted. Such a handshake is now abandoned and reported as `unfinished`. A run in which no socket opened for that reason exits 1. A second Ctrl-C also stops waiting for close frames. (#667)
- Averaging a baseline glob rounded the mean, so a change exactly at a `--fail-on` limit could count as a regression although the same single baseline passed. Rules now use the exact mean. (#671)
- The documentation now says that the `error_rate` of a baseline glob is total errors over total requests, for the run and for each step. The rate is also exact now: a change exactly at a `--fail-on` limit, such as from 2/3% to 5/3% with `+1`, no longer counts as a regression. (#673)
- Scenarios with more than 500 step names: a failed request could be counted twice, once under `[other steps]` and once under its own name, so a `--threshold` on that step could pass. Requests, errors and latencies of an attempt now always share one name. (#674)
- `--data NAME=FILE` no longer needs the file it replaces: pywrkr used to exit 64 when that file was missing or lacked a column. Only the replacement is opened and checked. (#675)
- A scenario step whose `name` is not a string, or whose `body` holds a value that JSON does not have, such as an unquoted YAML date, now exits 64 before the first request. It used to fail in the middle of the run. (#676)
- `har-import` now keeps URL-encoded forms that a recording lists as `postData.params`. They were dropped without a message. A form that cannot be converted, such as a multipart form, gives a warning. (#677)
- `har-import` and `openapi-import` with `--format url-file` no longer write methods that `--url-file` refuses, such as `TRACE` or `PROPFIND`. Those requests are reported as skipped, and the import fails if no other is left. (#678)
- `openapi-import`: path parameters with similar names, such as `user-id` and `user_id`, no longer damage each other's placeholder. Each unknown value gets a name of its own, and the report asks only for values that are in the step. (#679)
- `openapi-import`: a property whose example, default or first enum value is null is sent as `null` if the schema allows it. It became a `${...}` placeholder that the user had to fill. (#680)
- The pytest plugin works with `--pywrkr-run -n 1`. xdist used to restart its worker again and again and ran no test. Several workers given with `--tx` are now refused once, before any worker starts. (#681)
- `--pywrkr-json` writes a separate file for each test. Tests whose ids differ only in punctuation, such as `test_x[a/b]` and `test_x[a-b]`, overwrote each other, and a very long id could not be written. **Behaviour change:** every file name now ends with a short hash of the node id, for example `test_perf.py-test_health-1a2b3c4d5e.json`; update a CI job that uses a fixed name. (#682)
- The image workflow no longer tries to push to Docker Hub in a repository without Docker Hub secrets. That failed the whole publication, including the one to GitHub Container Registry. (#683)
- `pywrkr summary` checks an `--autofind` file before it writes anything. A malformed step or user count is an error with exit code 64. It could be reported as a success, such as "Max sustainable users: -2", or end in a traceback. (#685)
- **Behaviour change:** the GitHub Action refuses `fail-on` rules when `baseline` is empty (verdict `usage-error`). It used to drop the rules and report `pass`. If a baseline is optional in your workflow, leave out the rules as well; `docs/ci.md` has an example. (#686)
- `openapi-import` writes array and object parameters by their `style` and `explode`. A query array repeats its name (`?tag=red&tag=blue`) instead of sending one string of JSON text. The report names a value that its style cannot hold. (#687)
- `openapi-import` keeps a request body whose media type is written with capitals, such as `Application/JSON`. The step had no body, and the report said that only JSON bodies are generated. (#688)
- **Behaviour change:** `pywrkr.run()` raises `ValueError` before the run for option combinations that the command line refuses. Examples are `users` with `duration=None`, a `ramp_up` that is not shorter than `duration`, and a metrics endpoint that is not a usable URL. Such a run used a hidden 60-second duration, ignored the option, or failed only after the whole load. (#698)
- A `-p`, `--url-file` or `--data` file that cannot be read is an error with exit code 64 instead of a traceback with exit code 1. Every named input file can now also be a pipe, such as `<(cmd)`, and every text file may start with a UTF-8 byte order mark. (#699)
- The command line and `--master` refuse a `ws:` step whose URL is not a usable `ws://` or `wss://` address, with exit code 64 before the run. Such a run could pass with half of its requests failed. Messages about a scenario step now always count from 1, as the report does. (#700)
- **Behaviour change:** an option that the chosen mode does not use is now always refused with exit code `64`. Before, `--expect-workers`, `--bind`, `--port` or `--worker-secret` without `--master`, `-v` with a `ws://` target, and every option next to `--worker` were dropped without a message. `-v` now works with `--autofind`. (#701)
- `pywrkr.run(config)` parses threshold strings in a `Config`, as it does for the `thresholds` keyword. Before, the whole benchmark ran and its result was then lost in an `AttributeError`. (#702)
- Live latency values of a distributed run (`--export-interval`) count each worker by its number of requests, as the final report does. Before, a slow worker with little traffic could set the cluster's p95. The live minimum and maximum are now exact. (#703)
- A worker that disconnects while the master waits gives its place back, with a warning, and its replacement can connect. Before, the run started without it and failed at the end. A surplus worker is now also rejected when several workers authenticate at the same time. (#704)
- A snapshot of `--export-interval` no longer holds up the load at a high request rate. It took about 160 ms for 260,000 requests, which the report showed as the target's maximum latency, and now takes about 2 ms. Live percentiles and the median come from a random sample of at most 10,000 latencies per interval; the other values cover every request. (#705)
- A distributed run without `-d` no longer loses all results after 10 minutes: the master waits for every worker that is still connected. It notices a worker whose host disappeared after about two minutes. When the limit of a run with `-d` ends, the message names it. (#706)
- `--ssl-verify` and `--ca-bundle` trust the same CAs with `--http2` as without it: those of the system, plus the ones in the bundle. Before, `--http2` trusted the CAs of the `certifi` package, or only the bundle. (#707)
- **Behaviour change:** the check that refuses to send credentials over unverified TLS now also knows headers such as `X-JWT`, `Cf-Access-Jwt-Assertion`, `X-Pass` and `OK-ACCESS-PASSPHRASE`, and no longer refuses `Idempotency-Key`, `X-Cache-Key` or `X-Author`. `har-import` uses the same rule, so it now also warns about `X-Session`, `X-Authentication` and `X-CSRF`. (#708)
- A WebSocket run redacts URLs in the message about a crashed socket, and says why it exits `1` when every handshake failed. The threshold table names the target in every mode, the `--fail-on-rate` message of a distributed master says when the target is an average, and `-v` logs the same settings with and without `-u`. (#709)
- `--traffic-profile csv:FILE` keeps the first point of a file that starts with a UTF-8 byte order mark. A first row with a number only in the second cell, such as `O,10`, is refused instead of taken for a header. (#710)
- An `--autofind` step computes RPS over the measured time instead of `--step-duration`, so short and interrupted steps show the right rate. An error rate exactly on `--max-error-rate` passes, and the values in the `--json` file are no longer rounded. (#711)
- The `--live` dashboard no longer slows down the load. Its percentiles come from a random sample of about 5,000 latencies, so a refresh costs the same in a long run, and the first panel is drawn before the run starts. (#712)
- The multi-region pipeline refuses more than 4 workers per region, and a CPU and memory pair that Fargate does not have, in `Validate Parameters`. Before, such a build stopped only at `terraform apply`. (#713)
- `har-import` and `openapi-import` check what they write with the rules of the scenario and URL-file loaders. A recorded request with a template that cannot be filled is left out with a warning, header values and bodies of another JSON type become text, an empty URL file is an error (exit 64), and `--think-time`, `--think-time-multiplier` and the `openapi-import` `--timeout` refuse negative, NaN and infinite values. (#714)
- `har-import` names the steps whose recorded path, headers or body hold `${...}`, which the scenario runs as a template. (#715)
- `openapi-import` puts auth headers only on the operations that need them: it reads each operation's own `security`, and `security: []` gives a step without an auth header. (#716)
- `openapi-import` uses the first entry with a `value` in the `examples` of a parameter or a request body, after its `example` and before the schema. (#717)
- `openapi-import` puts the path of a relative `servers[].url`, such as `/api/v1`, into the steps, takes the host from `--base-url` or the URL of the spec, and fills server variables with their defaults. The report says how it read the server URL. (#718)
- **Behaviour change:** a CSV data file or traffic profile with a quoted value that is not closed, or that has text after its closing quote, is an error with the line number (exit 64). Before, one stray quote could hide the rest of the file. A value longer than 131,072 characters is now read. (#719)
- The `test-otel` CI job runs the whole test suite with the `otel` extra and fails when a test skips itself for a missing package, so the OTel redirect and secret-redaction tests are now a gate. (#720)
- The import examples are what today's importers write: the documented `har-import --include-static` command works, and `openapi-import-scenario.json` requests the right paths. The hand-written assertions are now in `examples/scenario-assertions.json`. (#721)
- The `config` block of the results records `rate_ramp`, `traffic_profile`, `ramp_up`, `think_time`, `think_time_jitter`, `message_interval` and `http2`, and `pywrkr compare` and `--baseline` warn when they differ. With `--strict-config` such a comparison now exits 1. (#722)
- The statistics of a finished run are computed once and shared by the exports, the gates and all reports, so a run with several outputs ends sooner. `pywrkr compare` and `pywrkr summary` treat `rps` and `transfer_rate` of a run with no duration as not measured, as the live gate does. (#723)
- `har-import` skips an entry whose method is not text or whose URL cannot be read, with a warning, instead of stopping or making a request with the method `123`. A huge `status` or `time` no longer ends in a traceback. (#689)
- A JSON path with a dotted wildcard, such as `$.*` or `$.items.*`, is refused when the scenario loads. It was read as a key with the name `*`; write `$["*"]` for such a key. (#690)
- **Behaviour change:** `--live` together with `--master` exits with code 64 before it waits for workers. The option had no effect there. Use `--export-interval` to follow a distributed run. (#691)
- A master that cannot listen, for example because the port is in use, prints one line with the address, the port and the reason instead of a traceback. The exit code is still 1. (#692)
- The examples in `pywrkr compare --help` and `pywrkr summary --help`, and the warning for `--baseline` without `--fail-on`, show `%` instead of `%%`, so a copied rule works. (#725)
- The Jenkins HTML report (`infra/jenkins/generate_report.py`) shows `n/a` without a colour instead of a green latency when every request failed or when a value is missing from the results file, and it says that all requests failed. (#737)
- The status code chart of the HTML report has a grey "no response" part for requests that got no complete response, so its shares match the terminal. In a WebSocket run both reports now give the shares of the handshakes, not of the messages. (#742)
- `openapi-import` and `har-import` no longer end in a traceback for a field of an unexpected type: an empty YAML key counts as empty, and a wrong type or a YAML value that does not fit its type gives a one-line error with exit code 64. In a YAML spec, every key (such as `on` or `200`) now stays the text that is written. (#740)
- **Behaviour change:** `-t`/`--threads`, which never changed the load, no longer makes `--strict-config` fail or adds a config warning when two runs use different values. Each connection of a scenario run without `-u` now has its own user number in the log, and the help says that the option has no effect. (#726)
- The bars of the response time distribution in the HTML report have labels with enough decimals to tell them apart, and a tooltip with the range that the bar covers. The terminal histogram also uses more decimals when latencies above a second, or very close together, gave equal ranges. (#743)
- **Behaviour change:** a plain `-c` run keeps the server's cookies when the target is an IP address, as it already did for a host name, with `-u` and with `--http2`. Before, every request to `http://127.0.0.1/` started a new session; `--no-session-cookies` gives the old behaviour. (#733)
- The documentation now describes the current behaviour in four places: `==` in a threshold compares the exact value, `-l` in a scenario compares each step with itself, a scenario `ws:` step can fail with `ws_closed_by_peer`, and a `--url-file` baseline is not saved when an output file cannot be written. (#745)
- `har-import --assert-status` no longer asserts a recorded 304 or 206 when the request header that leads to it (`If-None-Match`, `If-Modified-Since` or `Range`) is not in the generated scenario, and one warning names these steps. (#738)
- **Behaviour change:** a method or a header name that HTTP cannot send (`-m 'GE T'`, `-H 'a b: x'`, `PYWRKR_HEADERS`, scenario steps, the Python API) and a negative `--ws-reconnect-delay` are refused before the run with exit code 64, instead of failing request by request. `-m get` is now the same as `-m GET` with `--autofind` and a `ws://` target. (#729)
- **Behaviour change:** A file from `--save-baseline` lists failed metric exports in `export_errors`, like the `--json` file, so `pywrkr summary` reports them for that file too and exits 4. (#744)
- **Behaviour change:** the Python API refuses `timeout_sec=None` with a `ValueError` before the run, also in `run_autofind`; every worker of a timed run crashed on it and no request was sent. `None` for `connections`, `threads`, `ramp_up`, `think_time` and `think_time_jitter` gets the same clear error. (#734)
- When no `--autofind` step fails, the terminal and `pywrkr summary` report `at least N` users instead of a maximum, because the ramp ended before it found a limit. The JSON file has the new key `limit_found` for this case. (#728)
- The `openapi-import` report now fits the file that was written: it no longer says that `--data` can set a plain `${name}`, it lists required cookie parameters under Skipped and query and cookie API keys as not written, and for a URL file it gives the number of URLs, names only placeholders that are in the file, and says when request bodies or header parameters are lost. (#739)
- A scenario step with an `assert_max_latency` that has no time unit, such as `500`, now logs a warning that names the step when the file loads, as `--threshold` does. The number still means seconds. (#736)
- A YAML scenario with a value that does not fit its tag, such as `!!bool abc`, ended in a traceback and exit code 1. It now gives one line with the position and exit code 64. `openapi-import` had the same fault for an empty `!!int` or `!!float`. (#850)
- With `--follow-redirects`, a redirect from `http` to `https` ignored `--ca-bundle`, and with `--http2` or a `ws://` target it verified certificates although verification was off. The redirect target now gets the settings of a direct `https` target. (#848)
- With `--http2`, a request that was handed to a closed connection twice in a row was counted as `LocalProtocolError`. Nothing had been sent, so it is now tried again until its timeout, and then counted as `TimeoutError`. (#847)
- All sockets of a `ws://` run shared one cookie jar, and cookies of an IP address were dropped. Each socket now keeps its own cookies, also over a reconnect, and `--no-session-cookies` works for these targets instead of being refused. **Behaviour change** for servers that set cookies in the handshake. (#852)
- An OpenTelemetry collector that cannot be reached held the end of a run for 20 to 60 seconds. pywrkr now gives up after about 3 seconds per push and names the reason, and it does not send a failed push a second time. (#853)
- The status chart of the Jenkins report left out requests that got no answer: with 90 of 100 requests failing to connect, it showed 100% status 200. It now has a "no response" slice, like the report of pywrkr. (#849)

### Security

- The table of `pywrkr compare` and `--baseline` escapes control characters and line breaks in step names, paths, warnings and notes. The error messages of `compare` and `summary` do the same. (#724)
- `openapi-import` refuses a spec whose YAML aliases expand to more than 4 MiB. Nested aliases let a file of a few hundred bytes grow about ten times per level, until the memory was full. (#851)
- `openapi-import` stops with an error when the examples for the requests would be larger than 32 MiB in total. Schemas that refer to each other with `$ref` grew by a factor per level, so a small spec could fill the memory. (#861)

### Changed

- **Behaviour change:** a scenario file with an unknown key, such as a misspelled `assert_statuss`, or with `send`, `expect_message_contains` or `hold` in a step without `ws`, is now refused with exit code 64 and a hint; before, the key was ignored and the run could pass without its check. For notes use `description` or a key that starts with `_`, `$`, `#`, `//` or `x-`. (#727)
- Internal clean-up: runs with `-c`, with `-u` and with a scenario now share one implementation of the stop conditions, `--rate`, the request count and the throughput series. Results, output and exit codes do not change. (#735)
- **Behaviour change:** the multi-region Terraform stack no longer has the variable `confirm_production`, which nothing checked. Remove it from your `terraform.tfvars`; the production confirmation of the Jenkins pipeline (`CONFIRM_PRODUCTION_TARGET`) works as before. Other unused settings and module outputs of both AWS stacks are gone too. (#741)
- The terminal, HTML report, `summary`, `compare` and the pytest plugin show a metric value in the same form, for example `42.67KB/s`, `4.77MB`, `1.234s` and `43,703`; the `--autofind` table shows latencies below a millisecond, `summary` of a `--url-file` result explains an unmeasured `step:` tail percentile, and `compare --format json` gives the unit `rate` for a step's `requests_per_sec`. (#746)
- A Prometheus push to a URL with an empty user name and password (`http://:@host`) sends no `Authorization` header, as the download of an OpenAPI spec already did. A distributed master that gives up waiting for workers closes each connected worker within a second, also when the connection does not close cleanly. (#731)
- The tests that run the command line share one set of helpers, and they fail when pywrkr prints a Python traceback, so a crash can no longer pass as an expected exit code 1. The tool itself does not change. (#732)

### Added

- With `--export-interval`, the snapshots now carry two new gauges: `pywrkr_active_users` (runs with `-u`) and `pywrkr_target_rate` (runs with `--rate`, following a ramp or a traffic profile). A distributed master exports the sum of its workers. (#730)

## [6.0.0] - 2026-12-22

A correctness release: settings that were silently ignored now work or are refused, distributed runs evaluate every scenario assertion, scenario steps run as the file describes them, the Terraform stacks and Jenkins pipelines start valid runs and report the real verdict, and the documentation is rewritten.

Check before upgrading: many entries are marked **Behaviour change**. Commands with options that had no effect exit with 64 (mostly with `--autofind`, `ws://` targets and `--ws-*` options). In scenarios, `think_time: 0` means no pause, a 4xx or 5xx status that `assert_status` expects is not an error, and a file that could not work is refused at load. Upgrade the master and all workers together: a worker from an older version can have its result discarded.

### Changed

- The documentation is rewritten and checked against the code. The README is a short overview, the reference is in `docs/` (command line, load modes, scenarios, importing, protocols, distributed mode, output, observability, CI, Python API, architecture), and the infrastructure guides are shorter. The tests that kept the README in step with the command line, the Action outputs and the image extras now check `docs/`.

### Fixed

- `openapi-import` no longer loses the path of the server URL. With `servers: https://api.example.com/v1` (or `--base-url`) the generated scenario requested `/widgets` instead of `/v1/widgets`, because a run uses only the scheme, host and port of `base_url`. The path is now part of each step `path`, and `base_url` holds only the origin. **Behaviour change:** if you added the prefix to an imported file by hand, do not add it to a new import. The url-file output is unchanged. (#551)
- `har-import --preserve-headers` no longer copies the HTTP/2 pseudo-headers (`:authority`, `:method`, `:path`, `:scheme`) into the scenario. A server refuses a request that carries them, so every replayed request failed with 400. (#555)
- `-A` and `PYWRKR_BASIC_AUTH` are now sent with the handshake of a `ws://` or `wss://` target. They were accepted and silently dropped, so the run tested the anonymous path. (#563)
- `--ws-reconnect-delay` now applies before every reconnect. It applied only after a failed handshake, so a server that accepted a socket and then closed it was flooded (thousands of handshakes per second from one connection). **Behaviour change:** a `--ws-reconnect` run against such a server now makes about one attempt per second and connection by default. (#564)
- `--autofind` now refuses options that it silently ignored, with exit code 64: `--scenario`, `--data`, `--data-strategy`, `--ramp-up`, `--http2`, `--follow-redirects`, `--no-read-body`, `--no-session-cookies`, `--latency-breakdown`, `--live`, `--csv`, `-w`, `--html-report`, `--baseline`, `--save-baseline`, `--fail-on`, `--strict-config` and `--compare-format`. With `--scenario` it reported the capacity of a load that was never tested, and with the baseline options a CI gate passed without a comparison. **Behaviour change:** remove these options from an autofind command. (#561)
- `--autofind` failed every step for a healthy target slower than about 1 second, because requests that pywrkr cut short at the end of a step counted as errors. They now get up to `--max-p95` more seconds to be answered. Those still open after that are shown as `cut off` and are not errors, but the time they waited counts in the percentiles. **Behaviour change:** a step with a slow target can take up to `--max-p95` seconds longer (at least 1), and a step in which the target stops answering fails as `stalled`. The steps in `--json` and `StepResult` have the new fields `cut_off` and `stalled`, and the step table and `pywrkr summary` show both. (#694)
- `--prom-remote-write` with a query string pushes to the right path. `/metrics/job/pywrkr` was appended after the query, so the metrics went elsewhere and the export still counted as successful. (#568)
- `pywrkr.run()` and `pywrkr.arun()` raise `ValueError` for a load option that is out of range. `duration=0` never returned, `threads=0` raised `ZeroDivisionError` and `connections=0` returned an empty run with exit code 0. (#570)
- Scenario mode works in both Terraform stacks. They left out `target_url`, which a master always needs, so the master stopped with `--master requires a target URL` and ECS restarted it. The sample files in `infra/scenarios/` use the current scenario format. (#574)
- Both Terraform stacks pass `-c` in virtual-user mode, with at least one connection per user. Each worker sent all its users through 10 connections, and the wait for a free one was measured as latency. **Behaviour change:** a stack with `users` above 10 now opens more connections, and its latencies are not comparable with earlier runs. (#575)
- The single-region Jenkins pipeline reports the result, always stops the load, and works in every region it offers. A threshold breach marks the build unstable and another failure fails it; the services are scaled to 0 also after a failed or aborted build, where they used to repeat the test against the target; and `AWS_REGION` applies to every `aws` command. **Behaviour change:** a region other than `us-east-1` has its own state key, `<region>/` plus `TF_STATE_KEY`. (#576)
- The multi-region Jenkins pipeline creates the ECR repository before it pushes the image, and reads the exit code from the log of the task that produced the results. It took the code of any stopped task, and wrote 0 when it found none; an unknown code now counts as a failure. (#577)
- `har-import` warns when a recorded URL has user info (`user:password@`), which it copies into `base_url` or the URL lines. The warning does not show the value. (#556)
- The `-w` HTML table shows the real `export_errors` and `interrupted` values. It always showed `[]` and `False`. (#569)
- `pywrkr summary` ends with a one-line error and exit code 64 when `-o` or `--github-output` cannot be written, instead of a traceback. (#571)
- `--fail-on` accepts every step name that `--threshold` accepts, so a default name such as `Step 1: GET /a` can be compared with a baseline. (#572)
- The report of a distributed run no longer loses data: it shows the request count with `-n`, the HTTP/2 protocol warning, and the `websocket` section of a scenario with `ws:` steps. When a worker runs an older version, the `websocket` section is left out with a warning. **Behaviour change:** the JSON `config` of a distributed run now also records `num_requests`, `read_body` and the scenario mode, so a comparison with a baseline from an older distributed run can report a config difference, which fails with `--strict-config`. (#573)
- An `extract` rule with source `header` ignores the case of the header name, and so does `assert_header` with `--http2`. `x-trace-id` did not match `X-Trace-Id`. (#552)
- `think_time: 0` on a scenario or a step means no pause. It was replaced by `--think-time`, which is 1 second by default and now applies only when neither sets a value. **Behaviour change:** a file from `har-import` holds `think_time: 0`, so its steps without a recorded pause no longer wait a second; with `--no-think-time` it now sets no value. `openapi-import --think-time 0` writes the 0. In the library, `Scenario().think_time` is `None` instead of `0.0`. (#553)
- A 4xx or 5xx status that a step's `assert_status` expects is a success. It was counted as an error, so a negative test broke an `error_rate` threshold, and a run of only such steps exited with 1. The status code counts still show it. **Behaviour change:** such runs report fewer errors than before. (#557)
- A step's own content type is kept whatever the case of its name. With an object or array body, a lower-case `content-type` was replaced by `application/json`. (#559)
- `--autofind` refuses values that cannot work, with exit code 64: `--start-users` below 1 (it ended in a traceback), `--step-duration` of 0 or less (0 ran 60-second steps), `--max-p95` of 0 or less, a negative `--max-error-rate`, and values that are not a number. `run_autofind()` raises `ValueError` for such a `step_duration`. (#562)
- A `ws://` or `wss://` target refuses options that had no effect, with exit code 64: `--export-interval`, `--live`, `-t`, `--think-time`, `--think-jitter`, `--no-keepalive`, `--no-session-cookies` and `--no-read-body`. Metrics are exported once, at the end. **Behaviour change:** remove these options from a WebSocket command. (#565)
- A WebSocket that the server closes is counted as one dropped connection and one error. With `--ws-message` it was also counted as a failed send. (#566)
- `--ws-message-interval`, `--ws-max-message-size`, `--ws-close-timeout` and `--ws-reconnect-delay` are refused on an HTTP target like the other `--ws-*` options, and the error for `-C` names `--cookie`. `--follow-redirects` works for a `ws://` target, as 5.0.0 announced; `-A` is kept only while the redirect stays on the same scheme, host and port. **Behaviour change:** an HTTP command with one of these four options exits with 64. (#567)
- A `think_time` that is a string, a boolean, negative or not finite is refused when the scenario loads, also for a `Scenario` built in code. A string crashed the worker at the first pause. **Behaviour change:** a file with a negative `think_time` no longer loads. (#554)
- `assert_json`, `assert_header`, `assert_body_regex` and `assert_max_latency` on a `ws:` step are refused. They were never evaluated, so a step that should fail passed. **Behaviour change:** use `expect_message_contains` instead. (#558)
- A placeholder for a data set that is not declared is refused before the run, also without `--data`, and the row check of the `unique` strategy counts the `-c` connections as users when there is no `-u`. Both mistakes were found only during the run. **Behaviour change:** a `unique` data set with fewer rows than `-c` (10 by default) is refused; add `-c` or `-u`. With `on_template_error: keep_literal` an undeclared data set is allowed, because the text is sent as written. (#560)
- Workers evaluate `assert_json`, `assert_header`, `assert_body_regex` and `assert_max_latency`. The master did not send them, so a distributed test passed where the same test on one node failed. **Behaviour change:** distributed runs of such scenarios can now fail. The result of a worker from an older version, which skips these rules, is discarded and the run counts as partial; upgrade the workers together with the master. (#588)
- An unquoted YAML date in `assert_json` is refused when the scenario loads, with the advice to quote it. It raised an error on every response. (#588)

## [5.0.0] - 2026-12-22

A security release: redirects, step paths and `ws:` URLs can no longer carry the run's credentials to another host, a target can no longer fill the error breakdown or forge report and log text, the GitHub Action and the PR comment are hardened, and the container images and Jenkins pipelines are pinned and run without root. Target credentials can now come from the environment or a file.

Check before upgrading: two entries are marked **Breaking** (credentials are refused over unverified TLS, and with `--worker-secret` the master and every worker must run this version), and many entries are marked **Behaviour change**, among them: `--follow-redirects` no longer sends custom headers to another origin, WebSocket handshakes no longer follow redirects without it, a scenario step path or templated `ws:` host must stay on the target, the Action's `url` input must be a URL, the GitHub API and OTLP export no longer follow redirects, unregistered status codes are grouped in the error breakdown, and the multi-region image and Terraform stack changed (Python 3.13, non-root, Terraform 1.9).

### Added

- Target credentials can come from the environment or a file, so they stay out of the process table (CWE-214). `PYWRKR_BASIC_AUTH` (`user:pass`; `-A` wins), `PYWRKR_COOKIE` (a Cookie header value; any `-C` replaces it) and `PYWRKR_HEADERS` (one `Name: Value` per line; merged, and `-H` wins for the same name ignoring case) are read by the CLI, and an empty one counts as unset. `-A @FILE` (a value that starts with `@` and has no `:`) reads one `user:pass` line, `-H @FILE` reads one header per line, and `-C @FILE` (no `=`) reads one cookie per line; files are UTF-8, at most 64 KiB, and pywrkr warns when one is readable by other users. Errors name the source and line, never a value, and the `-H` format error no longer repeats the header. `--autofind` and `ws://` targets name the variable in their error. **Behaviour change:** a literal `-C` value that starts with `@` and has no `=` is now a file path (before, it was sent as a cookie). **Behaviour change:** a cookie with CR, LF or NUL is refused from every source. `SECURITY.md` now says that `--master` sends the credentials to the workers in clear text. `--worker` with an unreadable `-A`, `-H` or `-C` `@FILE` now exits 64 when the arguments are parsed, as every converter runs before the worker starts. (#505)

### Fixed

- A release tag now publishes the versioned container images (for example `4.1.0` and `4.1`). `docker-publish` waited for the release event, which GitHub does not send for a release that another workflow creates, so each release needed a manual run.

### Security

- The OTLP metrics export no longer follows a collector's redirect (CWE-200, CWE-918). `opentelemetry-exporter-otlp-proto-http` up to 1.44 followed it and sent `OTEL_EXPORTER_OTLP_HEADERS`, which usually hold an API key, to whatever host it named; 1.45 and later do not follow, but counted a 3xx as delivered. pywrkr now switches redirects off on the exporter's session with every supported release. **Behaviour change:** a collector 3xx is a failed export (exit 4, and listed in `--json`), so `--otel-endpoint` must name the final URL. The `otel` and `all` extras now exclude exporter 1.45.0, which has no `requests` session to guard. The guard fails closed: with an exporter release it cannot guard, nothing is sent and the export is reported as failed. (#541)
- A target can no longer fill the error breakdown with status codes of its own choosing (CWE-770). Every code became its own key (`HTTP <status>`, `AssertStatus: ... got <status>`, `ws_handshake_<status>`, `WSHandshake <status>`), so 900 different codes used up most of the 1,000-key limit and later errors, such as timeouts, were counted only as `[other errors]`. Codes that `http.HTTPStatus` registers keep their key; the others are grouped as `1xx (unregistered)` to `5xx (unregistered)`, or `other` outside 100-599, and the master applies the same rule, and the key limit, to what workers send. A status below 100 or above 999 is now counted under `0` in `status_codes` (shown as `other`): aiohttp accepts `000`-`099`, which were separate keys, and the HTTP/2 client accepts any integer. **Behaviour change:** an unregistered code such as `522` is no longer named in the error breakdown; the status code distribution still counts it. (#542)
- The token of the PR comment action no longer follows a redirect to another host (CWE-200, CWE-522). If `GITHUB_API_URL`, a proxy or anything in between answered a GitHub API request with a redirect, urllib sent `GITHUB_TOKEN` to whatever host `Location` named. These requests now follow no redirect, same-host ones included: a 3xx is an error that names neither the token nor the `Location`, and the run still does not fail for it. A token with a control or non-ASCII character is refused before the request, because the header error repeated it. **Behaviour change:** after a repository rename, or with an API URL that redirects, the comment is not posted until the name or URL is current. (#540)
- Values that are not pywrkr's own text can no longer add markup to a markdown report (CWE-79, CWE-116). `pywrkr summary` (the GitHub Action's job summary and pull request comment) and `--compare-format markdown` (also with `--url-file`) inserted the title, target, mode, threshold and `--fail-on` expressions, endpoint methods and URLs, step names, baseline file names and warnings with little or no escaping, so a backtick or a line break in one could add links, images or `@team` mentions, or hide the rest of the report. They are now escaped as inline text, code spans or table cells; a backtick inside a code span is shown as `'`. The report the Action writes when pywrkr refuses its input shows the title as a code span. **Behaviour change:** markdown in the Action's `title` input or `--title` is shown as text. (#543)
- `--follow-redirects` no longer sends custom headers to another origin (CWE-200, CWE-918). `-H` and scenario step headers such as `X-Api-Key` went to whatever host a redirect named, because aiohttp and httpx remove only a few credential headers themselves. Once a hop changes the scheme, host or port of the first request, the run's headers are removed for the rest of the chain, for HTTP (both backends) and WebSocket handshakes; `Content-Type` is kept, custom `User-Agent`, `Accept` and `Accept-Encoding` values go back to the library's defaults, and cookies behave as before. **Behaviour change:** a target that redirects to another origin, `http` to `https` included, no longer receives these headers there; point the run at the final URL. The report says how many redirects left the origin this way, and the JSON output has `redirect_headers_withheld`. (#536)
- The multi-region image no longer runs as root (CWE-250) and has a `HEALTHCHECK`. As in the root image, `infra/multi-region/Dockerfile` creates `pywrkr` (uid 10001), switches to it, works in `/home/pywrkr` and checks `pywrkr --help`; `/scenarios/` is copied readable, and the master task still writes `/tmp/results.json`. The `multi-region-image` workflow checks the uid, the scenarios and the healthcheck command, and a test requires a non-root `USER` and a `HEALTHCHECK` in the final stage of every Dockerfile. **Behaviour change:** a derived image or task that writes outside `/tmp` and `/home/pywrkr`, or installs packages at run time, now needs its own `USER`. (#537)
- A value substituted into a scenario `ws:` step URL can no longer move the handshake, with the run's credentials, to another host (CWE-918). With `"ws": "${next}"`, a value extracted from a response or read from a data file received `-A`, `-C`, `-H` and step headers. A rendered URL whose scheme and host are not fixed in the scenario file must now use `ws` or `wss`, carry no user info, backslash, whitespace or control character, and name the host of the run's target URL (the port is not checked); otherwise the step is one `StepPathError`, no handshake is sent, the iteration ends and the user continues, and the value is not logged. Literal URLs, and URLs such as `wss://ws.example.com/feed?auth=${token}` whose host ends before the first placeholder, are not restricted. **Behaviour change:** a scenario that takes a `ws:` host or port from a variable, data file or function and points it at a host other than the target's now fails that step; write the host out in the `ws:` URL. There is no per-step opt-out. (#533)
- The multi-region image no longer uses a floating release-candidate base or an unpinned, isolated build (CWE-829, CWE-494). `infra/multi-region/Dockerfile`, which the multi-region Jenkins pipeline builds and pushes to ECR, was `FROM python:3.15-rc-alpine` (a moving tag, not a digest), ran `pip install build` with no version or hash, built in an isolated environment that fetched `setuptools` and `wheel` from the index, and compiled aiohttp from source with a toolchain. It now follows the root image: both stages use the same digest-pinned `python:3.13-alpine` base, the builder installs `requirements-build.txt` with `--require-hashes --only-binary :all: --no-deps` and builds with `--no-isolation` and `--network=none`, and the runtime installs the hashed `requirements-image.txt` (which covers the `[otel]` extra) and then the wheel built from the checkout with `--no-deps`, followed by `pip check`. The toolchain layer is gone. `tests/test_docker_pinned_deps.py` now runs its checks on every Dockerfile that a glob finds in the repository, Dependabot watches the multi-region base image, and a new `multi-region-image` workflow builds the image for pull requests (read-only token, nothing pushed). **Behaviour change:** the image runs Python 3.13, not 3.15-rc, and carries the `http2`, `tui` and `yaml` extras' packages too, as the root image does. (#532)
- The container image's builder stage no longer resolves its build backend from the index (CWE-829, CWE-494). It installed `uv`, whose isolated build fetched `setuptools` and `wheel` from PyPI with no version pin and no hash, and that code produces the wheel installed in the published image. The stage now installs `requirements-build.txt` with `pip --require-hashes --only-binary :all: --no-deps` and runs `python -m build --wheel --no-isolation` with `--network=none`; the `uv` image is gone from the Dockerfile. A change to `requirements-build.txt` now rebuilds the image in `docker-publish.yml`. The unused `infra/docker/Dockerfile` (floating `3.15-rc-alpine` base, unpinned `pip install build`, isolated build) is removed; no workflow, Jenkinsfile or Terraform used it. The README no longer lists the `uv` builder as an attested input. (#503)
- The multi-region Jenkins pipeline no longer builds Terraform variables from build parameters, and no longer lets a build aim the load at internal addresses (CWE-74, CWE-918). `jenkins.auto.tfvars` was assembled with string interpolation, so a quote or newline in a parameter such as `USERS` or `MASTER_CPU` could add or replace variables the Validate stage never saw (more workers, longer tests, extra regions). The variables are now written as `jenkins.auto.tfvars.json` with `JsonOutput`, and a leftover `jenkins.auto.tfvars` is deleted before `terraform init`. The new `infra/multi-region/jenkins/validate_parameters.py` checks every parameter before the first AWS call, with unit tests. `TARGET_URL`, `OTEL_ENDPOINT` and `PROM_REMOTE_WRITE` go through `validate_target_url.py`, and the production confirmation compares the parsed host (`https://shop10.com/` no longer counts as internal). `test_duration` now has a Terraform validation against `max_duration_seconds`, which the README had claimed. `*.auto.tfvars.json` is ignored by git. **Behaviour change:** targets on private, loopback, link-local or multicast addresses are refused unless their host is listed in the new `INTERNAL_TARGET_HOSTS` (in the Jenkinsfile `environment` block, not a build parameter). **Behaviour change:** an OTLP or remote-write endpoint without a scheme (for example `otel:4317`) is refused, and an internal collector needs an `http(s)://` URL and an `INTERNAL_TARGET_HOSTS` entry; the allowlist skips only the address check, so scheme and user info are still checked, and a refusal never prints the value. **Behaviour change:** the Terraform stack now needs Terraform 1.9 or later (a validation reads another variable). The master and worker tasks set `PYWRKR_DENY_PRIVATE_TARGETS` (variable `deny_private_targets`, default `true`; Jenkins sets `false` only for an allowlisted `TARGET_URL` host), so the address is also checked where each connection is made; an `IMAGE_TAG` older than the release with that variable ignores it. **Behaviour change:** numeric parameters must be whole numbers (`RATE=0.5` and `TEST_DURATION=60.5` are refused), `MASTER_CPU` and `WORKER_CPU` must be a Fargate size, and `CONFIRM_PRODUCTION_TARGET` must be `yes` or `no`. (#484)
- A scenario step path can no longer move a request, with the run's credentials, to another host (CWE-918, CWE-248). The path is appended to `scheme://host[:port]`, so `path: "${next}"` with an extracted or data-file value of `@other.host/x`, `.other.host/x` or digits that extend the port sent `-A`, `-C`, `-H` and step headers to that host, and with `--random-param` a value such as `@[::1/x` raised `ValueError` out of the worker and ended the virtual user. An HTTP step's rendered path must now be empty or start with `/`, `?` or `#`; otherwise the step is one `StepPathError` (no request is sent, the iteration ends, the user continues), and an unparsable request URL is counted as `InvalidURL` instead of crashing the worker. The rendered value is not put in the log or the error key. **Behaviour change:** a literal HTTP step path that does not start with `/`, `?` or `#` (for example `@10.0.0.5/x`) is refused when the scenario loads (`ValueError`, exit 64), also for `pywrkr.run` / `arun` and for a distributed worker (the runtime check still protects `run_benchmark`), including a path such as `@host/${id}` that starts with a literal, so the worker's link-local warning for such a step is gone. A full URL in a path, which was appended to the base URL and never worked, now gives that error. With `on_template_error: keep_literal`, an unresolved `path: "${next}"` is now a `StepPathError`. New: `pywrkr.templating.StepPathError` and `pywrkr.config.is_same_origin_path`. `ws:` steps are not affected. (#493)
- The Action's `url` input can no longer inject pywrkr options, and the target's text can no longer issue workflow commands (CWE-88, CWE-77). A non-empty `url` must start with `http://`, `https://`, `ws://` or `wss://`, or the step fails before pywrkr runs (the value is not echoed), and it is passed last, behind `--`. Both steps that run pywrkr now turn workflow commands off around it (`::stop-commands::` with a new random token per run). The `Content-Encoding` the target sends is reduced to one to four plain coding tokens (`gzip`, `gzip, br`); anything else is counted as `other`, at most 32 distinct values are kept (more go to `other`), and the same applies to values received from workers and to merged stats. **Behaviour change:** a workflow that passed flags through `url` must move them to `args`; `gzip,br` is now reported as `gzip, br`. (#501)
- WebSocket handshakes and Prometheus pushes no longer follow redirects (CWE-918). The README promised that redirects are measured, not followed, but `ws://` runs and scenario `ws:` steps followed up to 10 redirects whatever `--follow-redirects` said, so a target could send every handshake (and custom headers such as `X-Api-Key`) to a host it chose, and the Prometheus push followed redirects from the gateway. A redirected handshake is now a handshake failure recorded under its status (`ws_handshake_302`, `WSHandshake 302`); with `--follow-redirects` WebSocket behaves as before, and a run without a `ws:` step gets no extra trace config. The push opens only `http` and `https`, never follows a redirect, and reports a 3xx as a failed export (exit 4). **Behaviour change:** a `ws://` target or a Pushgateway behind a redirect now fails; give the final URL (or, for WebSocket, pass `--follow-redirects`). Also fixed: `--latency-breakdown` with a `ws:` step no longer raises inside the trace hooks. (#494)
- A target's response can no longer stop a virtual user or fill the error breakdown (CWE-248, CWE-400). In scenario mode an extracted value with an unpaired surrogate (`{"token":"\ud800"}`) raised an unhandled `UnicodeEncodeError` in a string body or a WebSocket `send`, and under `--http2` a path or header with a control character, a very long path or a non-ASCII header value raised `InvalidURL` or `UnicodeEncodeError` from httpx; either ended the user for the rest of the run, so the run sent almost no load and exited 1. Such a value is now an `ExtractFailure` (`extracted value contains an unpaired surrogate and cannot be sent`), a literal surrogate in a body is a `TemplateError`, an unsendable httpx request is counted as `UnsendableRequestError`, and a WebSocket send that cannot be encoded is counted as a dropped connection. A deeply nested JSON body (`RecursionError`) is now an extract or assertion failure, not a crashed worker. The JSON parser's text, which the server chooses, was part of the error key, so a server could fill the 1,000-key breakdown. **Behaviour change:** the `ExtractFailure` key for invalid JSON is now `ExtractFailure: <var>: response body is not valid JSON`, without the `: Expecting value: line 1 column 2 (char 1)` suffix. Extract and template failure warnings are logged once per distinct error key; `error_types` carries the count. Unexpected exceptions are still reported as a crashed worker. (#504)
- The PR comment action edits only its own comment, and metrics export errors can no longer inject markdown into it (CWE-346, CWE-74). `find_marker_comment()` and `upsert_pr_comment()` ignored who wrote a comment, so anyone who could comment could copy the public marker and divert the report. A comment now counts only when its author is the token owner (looked up with `GET /user`), `github-actions[bot]` when that is refused, or the new `comment-author` input, which a GitHub App token needs (`<app-slug>[bot]`); the body must also start with the marker. If GitHub refuses the edit, the report is posted as a new comment. The exporter, endpoint and error of a failed metrics export are now shown as code spans (single line, backticks replaced, at most 300 characters each), and `pr_comment.py` reads the summary without newline translation. **Behaviour change:** `find_marker_comment()` takes a required keyword `author`. New: `upsert_pr_comment()` accepts `author=`, `resolve_comment_author()` is public, and the action has a `comment-author` input. An edit refused with 403, 404 or 410 posts a new comment; other HTTP errors still raise. (#502)
- The single-region pipeline no longer relies on one DNS lookup for `TARGET_URL` (CWE-367). Jenkins checked once that the host resolves to public addresses, then the Fargate tasks resolved it again, so a user who controls the DNS zone could change the record in between and aim the load test at an internal address. New environment variable `PYWRKR_DENY_PRIVATE_TARGETS` (`1`, `true` or `yes`; off by default; any other non-empty value that is not `0`, `false` or `no` is an error, exit 64) makes pywrkr refuse to open a target connection to a non-public address (loopback, RFC 1918, link-local, carrier-grade NAT, multicast, the NAT64, 6to4, IPv4-compatible and mapped IPv6 forms of those, local-use NAT64 `64:ff9b:1::/48`, site-local `fec0::/10` and IPv4-translated `::ffff:0:0:0/96`). It is checked where each connection is made, for HTTP and WebSocket runs, so it holds for changed DNS answers, IP literals and redirects. A run with `--http2` is refused while it is set, because httpx has no hook for it. A worker with an invalid value exits 1; the master cannot set it for a worker. The single-region Terraform stack sets it on the master and worker tasks (variable `deny_private_targets`, default `true`; an `IMAGE_TAG` older than this release ignores it). `validate_target_url.py` now also rejects multicast addresses (`ipaddress` reports them as global) and the IPv6 forms that wrap a private IPv4 address. (#485)
- One malformed frame from one worker no longer ends the distributed run with a traceback (CWE-248, CWE-1284, CWE-1287). A top-level JSON array or string, an error-type count of `"y"`, a `rate_span` or counter of 10**400, a negative `latencies_total_seen`, a progress frame with `seq: Infinity`, or a window sample near the float limit each raised out of `run_master`, so the honest workers' results, the `--json` file and the threshold verdict were lost. Now `_recv_msg` returns only JSON objects (a 5000-digit integer literal is a connection error too), and `_deserialize_stats` checks the type and size (at most 2**53) of every count, latency, step, timeline and breakdown value, names the field, and refuses negative counters. `_deserialize_progress` never raises and caps a frame at 100,000 samples. A result is trial-merged before it is kept, and a bad result or progress frame is logged against that worker and dropped. A failed streaming export interval is logged and counted instead of ending the run, and the window standard deviation no longer overflows. Frames from real workers are unchanged. (#488)
- A worker's result can no longer exhaust or hang the master through its `duration` or its `rps_timeline` timestamps (CWE-770, CWE-606). The reported `duration` sized the `rps_per_second` list (`2e7` allocated 20 million slots, `Infinity` raised `OverflowError` and lost the report), and one timeline timestamp of `2e5` printed 200,000 console lines while blocking the Ctrl-C and SIGTERM handlers. A `duration` that is not a number from 0 up to the master's collection budget (`3 * duration + 120` seconds, 600 in `-n` mode) is now ignored with a warning, and that worker's counters are still merged. A timeline entry must be `[time, count]` with finite numbers, and a timeline that spans more than the budget, a `rps_per_second` series longer than it, or a count above 2**53 discards that worker's result as malformed. The console timeline now has at most about 40 rows for any input, and `fit_rps_per_second` rejects a non-finite duration. Reports for normal runs are unchanged. (#487)
- Text from an imported HAR or OpenAPI document can no longer forge or hide lines in the terminal or a CI log (CWE-117, CWE-150). The base64-body warning, the "HAR spans multiple hosts" error, the `openapi-import` report (Authentication, Needs input and Skipped lines, built from path keys, security scheme and apiKey names and media types), the HTTP reason phrase and the fetch errors of a remote spec, and the `Error:` lines of `har-import` and `openapi-import` now write every non-printable character in its escaped form (`\x1b`, `\n`) through `safe_text()`. `har-import` skips an entry whose HTTP method is not a valid token, with a warning. Ordinary text, including non-ASCII letters, is unchanged, and generated files are unchanged. (#500)
- Text that pywrkr did not write can no longer hide, overwrite or forge lines in the terminal or a CI log (CWE-150, CWE-117). Step names (from an imported HAR or OpenAPI file or an admitted worker), the scenario name, error-distribution keys, `Content-Encoding` values, worker-reported HTTP versions, export errors (a server's reason phrase, including the OTel exporter's own log line), `--url-file` baseline keys, and the `-v 4`, request-error and step-failure log lines now pass through the new `pywrkr.terminal.safe_text()`, which writes every non-printable character (ESC, line breaks, C1 controls, line separators, bidirectional overrides, lone surrogates) in its escaped form (`\x1b`, `\n`). Ordinary text, including non-ASCII letters, is unchanged. **Behaviour change:** a stored export error is one printable line of at most 500 characters. The `HeaderInjection` key now shows the header name as written in the scenario (`HeaderInjection: ${h}`), so a response can no longer create new error keys. A `--baseline` file for `--url-file` with a control character in an endpoint URL is refused (its value is not printed). `--json` keeps the raw names, because JSON escapes them. (#499)
- Hardened the `openapi-import` spec fetch. The subcommand built its TLS settings from its own flags only, so `PYWRKR_SSL_VERIFY=1` and `PYWRKR_CA_BUNDLE` were ignored; it now reads them like the main command, and `--ca-bundle` implies `--ssl-verify`. Verification stays off by default (the maintainer decision on #491), so an `https` spec now prints a one-line NOTE on stderr, and a certificate failure points to `--ca-bundle`. The fetch used urllib's default opener, which followed redirects to `http://` and `ftp://` and read a body of any size; it now opens only `http` and `https`, follows at most 5 redirects, refuses `https` to `http`, and refuses a spec larger than 32 MiB. `user:password@` in the spec URL reached `http.client` unchanged and ended in a traceback that quoted the password; it is now sent as Basic auth on the first request only (never on a redirect), and errors, including `http.client` errors, no longer carry it. **Behaviour change:** that credential is refused over `https` without verification (exit 64) unless `--allow-insecure-credentials` or `PYWRKR_ALLOW_INSECURE_CREDENTIALS=1` is set, which `openapi-import` now accepts. The library default (`load_spec` without an `ssl_config`) still verifies. (#492)
- The pytest plugin, `--url-file` and library-mode logs no longer print a URL's credentials. The plugin's "no base URL is configured" error quoted the relative target with its query (`/v1/s?api_key=...`); it now keeps the parameter names and hides the values. The worker's `Request error` log carried aiohttp's exception text, which holds the request URL (a target that sends a malformed response can trigger it), and the `Worker N crashed` log carried exception text that can quote the URL; library and pytest runs have no log filter; both are redacted at the call site. The `--url-file` error for an unknown HTTP method quoted the whole line, with its userinfo and query; it now gives the line number and the method only. (#498)
- **Breaking:** credentials are refused over unverified TLS. Verification stays off by default (the maintainer decision on #491), but a run that sends `-A` basic auth, `-C` cookies, a credential header (`Authorization`, `*-Token`, `*-Api-Key`, `Cookie`, ...) or URL userinfo to an `https://` or `wss://` target without verification now exits 64 with an error that names `--ssl-verify`, `PYWRKR_SSL_VERIFY=1`, `--ca-bundle` and the opt-out, and sends nothing; the library API and the pytest plugin raise the new `InsecureCredentialsError`. For lab targets opt out with `--allow-insecure-credentials`, `PYWRKR_ALLOW_INSECURE_CREDENTIALS=1` or `SSLConfig(allow_insecure_credentials=True)`; a WARNING is kept. Also changed: `run()` and `arun()` now read `PYWRKR_SSL_VERIFY` and `PYWRKR_CA_BUNDLE` when no `ssl_config` is given; `--ca-bundle` and `PYWRKR_CA_BUNDLE` now imply verification instead of being ignored (and `--ca-bundle` wins over `PYWRKR_SSL_VERIFY=0`); `PYWRKR_CA_BUNDLE` with `PYWRKR_SSL_VERIFY=0` is an error (exit 64 for any run, whatever the target); a distributed worker frame without `verify` now means on (a non-boolean value is rejected), and the master serialises the opt-out. The default is unchanged. (#491)
- `openapi-import` and `har-import` no longer print a URL's credentials in errors and logs. After a spec downloaded, an invalid document (Swagger 2.0, a list, an unsupported version, no `paths`, bad YAML) put the full spec URL, with its token or password, into the error; the "file not found" error did the same for a URL without a scheme; and the invalid-YAML error quoted lines of the document. The URL is now redacted and the YAML error gives only the position and the problem. `parse_har` logged the full URL when a base64 body could not be decoded, and `har_to_url_file` logged it when an entry was skipped for control characters; both are redacted now. Local spec paths are still printed as typed (except a missing path that looks like a URL). (#497)
- The single-region Jenkins pipeline (`infra/jenkins/Jenkinsfile`) no longer runs shell commands from the `TARGET_URL` build parameter. The `Validate Parameters` stage put the value into the script text, so a single quote in it ended the argument and the rest ran on the Jenkins agent, and the SSRF check could be skipped. The value now reaches `validate_target_url.py` through an environment variable. If you copied this pipeline, update your copy. (#482)
- **Breaking:** with `--worker-secret`, the master and every worker must now run this version. The worker handshake could be reflected: both sides proved the secret with `HMAC-SHA256(secret, nonce)`, with no role and no link to the peer's nonce, and a worker signed any nonce it was sent. A listener that did not know the secret could relay one worker's challenge to a second worker, return the answer as the master's proof, and make the first worker run its config. Handshake version 2 sends `"v": 2` and a nonce from each side, and each proof is an HMAC over a role label and both nonces under a key derived from the secret. There is no fallback: a worker refuses an older master, and a master closes an older worker, and each logs that the other side must be upgraded. Upgrade the master and all workers together. Runs without a secret are unchanged, and the connection after the handshake is still plain TCP. (#486)
- The multi-region master task (`infra/multi-region/terraform/modules/pywrkr-master`) no longer runs the Jenkins parameters through a shell. It joined `TARGET_URL`, `THRESHOLDS`, `SCENARIO_FILE`, `OTEL_ENDPOINT` and `PROM_REMOTE_WRITE` into one `sh -c` string, so shell metacharacters in them ran as commands in the master container (command injection by anyone who can start the job), and the pipeline's own default threshold `p95 < 500ms` became an input redirection, so the master never started pywrkr. The arguments now reach pywrkr as separate argv items, as in the single-region module, and the five variables are validated in `infra/multi-region/terraform/variables.tf` (an http(s) URL without spaces, thresholds that are one line and do not start with `-`, an absolute scenario path). The first apply registers a new master task-definition revision and rolls the master service. (#483)
- `openapi-import` skips path keys that do not start with `/` and lists them under Skipped. A key such as `7/x` or `.evil.example/x` was joined to the base URL as text and moved the requests, with the `-A`, `-C` and `-H` values, to another host. A URL file whose line would leave the base URL's host is now an error. Hand-written scenarios are covered by #493. (#489)
- URL redaction in log lines and export errors now runs in linear time and no longer stops at `)` or `'`. The two patterns behind `_redact_urls` were quadratic, so an unauthenticated peer of the distributed master could freeze its event loop for an hour with one oversized `type` field before the HMAC check (CWE-1333), and a query secret after a `)` or `'` (`?fields=items(id)&key=...`, `https://user:pa)ss@host/`) was printed in clear (CWE-532). The master and worker now log peer-supplied values length-bounded, read handshake frames with a 4096-byte cap, and the `-v 4` request line passes the URL through `loggable_url`. (#495)
- `loggable_url` now drops `user:pass@` from text that is not a valid URL: a stray leading quote, `url=` prefix, `my_scheme://`, `http:/`, `http:///`, `//user:pw@host` and templated `${scheme}://user:pw@host/x`. These were echoed unchanged in CLI errors, step names and reports. An `@` in a later path segment (`/users/@me/x`) is kept. (#495)
- `openapi-import` treats text from the spec as data. A parameter example that looked like `${...}` skipped percent-encoding and could carry a line break into a URL file, so an example such as `${a\nDELETE http://host/x\n#}` added a request line; every spec value in a path or query is now quoted (only the importer's own placeholders, such as `${widgetId}` and `${uuid()}`, stay live), and a URL file line with whitespace or a control character is an error. An operation whose path key, header parameters or request body (keys and values) contain `${` is skipped, because the template syntax has no escape and pywrkr would run it, and is listed under Skipped by name and place, never the value; a security scheme or apiKey name with `${` gets no generated header. A `servers[].url` that is not an absolute http(s) URL without whitespace or control characters is ignored with a note (this includes relative entries such as `/v1`: pass `--base-url`), and an invalid `--base-url` exits 64. Property names in generated bodies are now sanitised the way parameter names are (`user-id` gives `${user_id}`). **Breaking:** `randstr()` is capped at 1048576 characters, and a longer one is refused when the scenario loads. (#490)
- Metrics endpoint credentials no longer reach logs, `--json`, HTML reports or `pywrkr summary` output. A `--prom-remote-write` URL with `user:password@` and no port made urllib raise an error that quoted the password, and an `--otel-endpoint` without a scheme was quoted in full in the log (CWE-209, CWE-532). `_redact_error` now also removes the endpoint's userinfo, its password and its query values (raw and percent-decoded; values under 4 characters are kept so that unrelated text is not damaged), and both exporters and the streaming path use it; the OTel endpoint check shows the endpoint through `loggable_url`. **Behaviour change:** a `--prom-remote-write` endpoint with `user:password@` now works: the credentials are sent as HTTP Basic instead of being passed to urllib. **Behaviour change:** an unusable `--otel-endpoint` or `--prom-remote-write` (a bad scheme, no host, whitespace or a control character) now exits 64 before the run, instead of exit 4 after it; the library API still reports a failed export. (#496)

## [4.1.0] - 2026-12-16

Ramps and traffic profiles send the load they ask for at any connection count, a `--rate` run reports its actual rate and can fail on a shortfall (`--fail-on-rate`), and `summary` reads `--autofind` and `--url-file` results.

Check before upgrading: `--rate-ramp` and `--traffic-profile` runs with many connections can send far more requests than before, and three entries below are marked **Behaviour change** (the file names of `--html-report` and `-e/--csv` with `--url-file`, the step names from `har-import`, and the exit code of `summary` for an `--autofind` file).

### Added

- A run whose responses were compressed now says so, and reports the compressed body bytes next to the decoded ones. `total_bytes` has always been the size after the client decoded the body, so against a gzipping origin "Total Transfer" and `transfer_per_sec_bytes` overstated the network bytes by the compression ratio, with nothing in the output to say so. The `--json` file records `content_encodings` (a count per `Content-Encoding`; `identity` is no encoding), `total_wire_bytes` (compressed body bytes summed from `Content-Length`, headers excluded) and `wire_bytes_responses` (how many responses the sum covers, since a chunked response declares no length); the report prints `Body Encoding: gzip: 100 (transfer counts the decoded body)` and `Wire Body: 3.91KB (100 responses, headers excluded)`, and the HTML report adds Content-Encoding and Wire Body rows. HEAD, 1xx, 204 and 304 responses count for neither, HTTP/2 responses are recorded like HTTP/1.1 (and `--verify-length` now checks them too: it never found the header there, so a server that declares varying lengths can report new `content_length_errors` under `--http2`), and a distributed run carries the fields from its workers (a worker that predates them is shown as `unknown` via `encoding_unknown_responses`, not as uncompressed). The report of a run with no compression is unchanged. `-H "Accept-Encoding: identity"` makes the transfer numbers the body bytes sent on the network, headers excluded. The README documents the semantics under "Transfer and compressed responses". (#450)
- The `--autofind` result file now carries the same header keys as the single-run and `--url-file` files: `schema_version`, a `config` block (`mode: "autofind"`, `url`, `url_host`, `connections`, `keep_alive`, `timeout_sec`, and the ramp knobs `start_users`/`max_users`/`step_multiplier`/`step_duration`/`max_error_rate`/`max_p95`), and the run's `--tag`s. Without them a consumer had to special-case the one artefact people compare across environments, and `--tag` was silently dropped. (#460)
- A `--rate` run reports `Actual RPS` next to `Target RPS` (as the README already promised) and says so when the target was missed: `WARNING: achieved 43.00 rps of the 200.00 target (78% of the requested load was not sent). Raise --connections (or lower --rate) if the target matters.` — `--users`/`--think-time` in user mode, where `--connections` does not apply. The achieved rate is measured over the `-d` send window (for `-n`, over the rate limiter's send span; the cluster master takes the longest span its workers report, and gives no `-n` verdict when a worker is too old to report one), not the wall clock, so a run that drains in-flight requests is not reported short (`Rate Window:` prints when the two differ); with `--rate-ramp` or `--traffic-profile` the comparison uses the ramp midpoint or the profile's exact average over the run (a cluster master applies the profile too, and multiplies the levels of an absolute `step` or CSV profile by the number of workers), and the warning calls it the `average target`. The warning sits after the totals rather than inside the rate block, a floor stricter than 10 % also warns (a failed run is never silent), and an interrupted run is not judged. New `--fail-on-rate PERCENT` fails the run (exit `1`) when the achieved rate is below that percentage of the target — in a single run and in a distributed master, from the merged cluster stats — with a threshold breach (`2`) still outranking it. `--json` records `rate_verdict` (window, target, achieved, shortfall, tolerance, `passed`, `fail_on_rate`, `floor_failed`) plus `target_rps`, `rate_achieved`, `rate_shortfall_pct`, and `config.fail_on_rate`. Off by default: failing on a shortfall would change the verdict of every existing pipeline. (#451)

### Fixed

- `--rate-ramp` and `--traffic-profile` now send the load they ask for, whatever the connection count. `RateLimiter.acquire` booked each slot at `1 / rate(now)` — the rate at the moment a caller *asked*, not the one that would hold when its slot fell due — so N connections reserved the next N seconds at the starting rate and the curve was never followed: `--rate 10 --rate-ramp 200 -d 4 -c 50` sent 41 of ~420 requests, `--traffic-profile business-hours -c 50` sent 22 of ~188. Each slot is now found by integrating the curve forward from the previous slot, so the schedule follows the ramp or profile at any concurrency. A zero-rate phase sends nothing: `step:levels=200,0,200 -c 50` sent 908 requests where the curve asks for ~400, because every waiting connection was released after a 0.1 s pause; the search now walks across a zero stretch, and only a token that straddled the boundary is emitted at the edge. Profiles name their breakpoints (step, square, spike, sawtooth, business-hours and CSV points), so a zero phase ends and a short spike starts at the right time, and a steep slope is followed exactly. A flat `--rate` keeps the closed form `previous slot + 1 / rate`, so its slots are the same numbers as before while the client keeps up, and a fixed `--rate 0` without a profile keeps its "no rate limiting" meaning. A caller that falls behind may now catch up at most 0.1 s of the schedule, flat `--rate` included (before: nothing), so waking a little late loses no requests and a stall is not followed by a burst of the whole backlog. A profile that starts at 0 sends nothing at t=0, and no slot is booked past the deadline or the end of the run. A profile that ends at 0 (`step:levels=100,0 -d 4`) lets the workers stop early, so the run's own Requests/sec is taken over the shorter time and reads high (100 rps for 2 s); the rate verdict and `--fail-on-rate` use the `-d` window and compare against the average of the whole curve. `send_span()` (which `-n` runs use instead of the wall clock) now reports the span the requests were actually released over, from the real release times when the limiter fell more than a slot behind its schedule: a run the client cannot keep up with — one connection, 20 requests at 100 rps — spans what it really took, so `--fail-on-rate` still catches it, while waking a millisecond late is not treated as a shortfall.
- The `--html-report` file of a run where every request failed no longer draws the Response Time Distribution and Response Time Percentiles charts from the failure latencies, which contradicted the `n/a` latency indicators on the same page. Both chart cards show a short note instead ("Every request failed, so there is no response-time ..."). The Latency Breakdown card is unchanged: it still shows the phases that were measured. A run with only some failures keeps both charts. (#454)
- **Behaviour change:** `--html-report` and `-e/--csv` in `--url-file` mode no longer overwrite one path once per endpoint. With two or more entries each endpoint writes `name-N.ext` (`name-1.html`, `name-2.html`, …; N is the endpoint's 1-based `index` in `--json`), so `--html-report r.html` no longer creates `r.html`: a CI step must upload `r-*.html` instead of `r.html`. A single-entry file keeps the path as given, and a path that ends with a separator or names a directory is left unchanged, so the write fails as in single-URL mode. Each HTML file carries the SLO verdicts of its own endpoint. This replaces the 4.0.2 note that the HTML file covers only the last endpoint. (#449)
- **Behaviour change:** `har-import` gives every generated step a unique name. The default name redacts the query, so two HAR entries that differed only by a query value produced the same name — and because per-step statistics and `step:` thresholds are keyed by it, the two endpoints were merged into one row with pooled latencies. Names now carry the 1-based index, exactly as the scenario loader names an unnamed step (`Step 1: GET /slow?ms=<redacted>`). Re-running `har-import` renames every step to `Step N: METHOD /path`, not only the duplicates, so `step:` thresholds, `--fail-on step:...` and baselines keyed by the old names must be updated; scenario files that were already generated are unchanged. (#455)
- `har-import --preserve-headers` now keeps the `Cookie` request header. It was in the hard-coded skip list, so a recording of a cookie-session flow generated a scenario that replayed unauthenticated while `Authorization` (the token case) was kept — silently, because a dropped header leaves no trace in the generated file. Client-managed headers (`Host`, `Connection`, `Content-Length`, `User-Agent`, `Accept-Encoding`, `Referer`, `Origin`, the `Sec-Fetch-*` hints) are still dropped, a skipped header that usually carries a session raises a warning naming it (never its value), the dropped header names are listed once at WARNING level, a kept `Cookie` raises the credential warning, repeated `cookie` fields are joined into one header, and the new `--skip-headers NAME` and `--keep-header NAME` flags drop more or bring one back (for example `Referer` or `Origin`). (#456)
- A CSV traffic profile now refuses a negative, `nan` or infinite rate or multiplier and a `nan` or infinite time, on the master and on a worker, naming the file, the line and the value, instead of silently behaving like "send nothing for that phase". A one-row profile is described as `1 point` rather than `1 points`. Duplicate timestamps stay allowed and are now documented: a repeated time is a step, the rate is not interpolated across it, and from that time on the last of those rows applies. (#457)
- `summary` (and so the GitHub Action's job summary and PR comment) now gates a `--url-file` result per endpoint. The top-level document has no latency fields on purpose, so every latency threshold was evaluated there, found nothing and reported `not measured` — a multi-URL run in which every endpoint met its SLO could never pass. With `--threshold`, each endpoint is checked on its own numbers and the step fails (exit `2`) if any endpoint breaches, naming it as `#N METHOD URL`. The markdown header now shows the endpoint count and the total requests instead of the mode key, an `Endpoints` table lists every endpoint (#, method, URL, requests, error rate, p95, req/s) with or without thresholds, and the headline rows say what they are: latencies are labelled `(worst endpoint)`, the error rate is total errors over total requests, and throughput is total requests over the summed endpoint durations (the endpoints run one after another, so adding their rates overstated it). The Action's `p50`, `p95`, `p99`, `rps` and `error-rate` outputs have the same meaning. Without `--threshold`, `summary` only reports, as for a single run. (#459)
- **Behaviour change:** `summary` (and so the GitHub Action) now renders an `--autofind` result file instead of printing an empty metrics table with the connection pool size as the load. The header names the ramp (`1-3 users`, `1s per step`), a table lists every step in run order with its users, req/s, p50/p95/p99, error rate and verdict, and the last line gives the maximum sustainable user count. It exits `0` when a count was found and `2` when none was (before: always `0`, or `4` after a failed metrics export); an interrupted ramp is reported as inconclusive and exits `0`, while the run itself exits `130`; a failed metrics export turns either `0` into `4`. `--threshold`, `--baseline` and `--fail-on` need the metrics of one run, so `summary` refuses them for such a file with exit `64`. The Action has a new `max-sustainable-users` output, and its latency, `rps` and `error-rate` outputs are those of the step at that user count. `compare` and `--baseline` (also with `--url-file`) name such a file as an `--autofind` result instead of saying it does not look like pywrkr `--json` output. Such a file is recognised whatever pywrkr version wrote it. (#473)
- The GitHub Action no longer crashes in its "Job summary" step when `pywrkr summary` refuses its input (exit 64). `summary` writes no file in that case, the `cat` failed the step, and every step after a failure is skipped, so the "Verdict" step never ran: its usage-error message was hidden and `soft-fail: true` was ignored. "Render summary" now creates the folder of `summary-file`, writes the outputs and the verdict first, and writes the reason to the summary file when pywrkr wrote none, also over the report of an earlier call; "Job summary", "Comment on the pull request" and "Verdict" run unless the job was cancelled, "Verdict" says the benchmark did not complete when an earlier step failed, `pr_comment.py` survives a missing file, and `summary-exit-code` is now an output of the action. (#476)

## [4.0.2] - 2026-12-16

The `--html-report` file shows the SLO verdicts and the full latency breakdown, and `-v 3` / `-v 4` print the per-request detail again.

### Changed

- The `--html-report` Latency Breakdown card now has a table below the chart of averages: Avg, Min, p50, p95 and Max for DNS Lookup, TCP Connect, TLS Handshake, TTFB, Transfer and Total, and the new and reused connection counts, formatted as the terminal formats them. A phase that was not measured shows `n/a` instead of `0`, in the table and in the terminal (a DNS, connect or TLS phase counts as not measured when no sampled request had it); it is left out of the chart. The card shows whenever breakdown data exists, and spans the full width. aiohttp reports TCP connect and TLS as one step, so TLS Handshake is always `n/a` and, on an https or wss target, both outputs now say that TCP Connect includes the TLS handshake. `--json` values are unchanged. (#445)

### Fixed

- The `--html-report` file now carries the SLO verdicts. A run with `--threshold` gets an "SLO Thresholds" card after the run details with each expression, the measured value as the terminal prints it (`not measured` when the metric could not be measured) and a PASS or FAIL status in text, then `Thresholds: ALL PASSED` or `Thresholds: SOME FAILED`, and the same percentile sample-size notes as the terminal. The verdicts are the ones in `--json`. A run without thresholds has no card. With `--url-file` the HTML file, and so its verdicts, covers only the last endpoint (#449): use the terminal summary, `--json` or the exit code for the whole run. `generate_gatling_html_report` takes a new optional `threshold_results` argument and, when it is left out, evaluates `config.thresholds` as `build_results_dict(..., include_thresholds=True)` does. (#444)
- `-v 3` prints the status code of every request and `-v 4` prints its method, URL, status, size and latency, to stderr, as documented. Both were silently dropped before, because the per-request lines are logged at `DEBUG` and the root logger stays at `WARNING`. The lines go to a dedicated `pywrkr.requests` logger, so no other pywrkr or third-party log lines appear, and this also works on distributed `--worker` nodes, which take the verbosity from the master. (#452)

## [4.0.1] - 2026-12-16

Fixes the GitHub Action and the documentation. The pywrkr package code is the same as in 4.0.0.

### Changed

- The README's GitHub Action examples use `kurok/pywrkr@v4.0.1` instead of `@v2`, its first example uses `--html-report` instead of the wrong `-w report.html`, and the "Stability" section says that the old package-level aliases were removed in 3.0. (#442)
- `SECURITY.md` lists 4.0.x as the supported version. (#442)
- The sample outputs in `examples/` were regenerated with 4.0.0. (#442)

### Fixed

- **Behaviour change:** the GitHub Action now fails before any request when its `baseline` input names or matches the `save-baseline` or `results-file` path, also through a glob, a symlink or a hard link, and also when the file does not exist yet. The Action reads the baseline after the run has written those files, so the run used to be compared with itself and the gate passed (or, with a glob, the run was part of its own average). Save to a path that `baseline` does not match. (#439, #440)

## [4.0.0] - 2026-12-15

### Changed

- **Breaking:** a distributed `--worker` whose run was cut short by SIGINT/SIGTERM, or by the master's stop request, now exits `130` instead of `0`, and its result carries `"interrupted": true`. A `--master` that receives such a result marks the merged run `interrupted` (JSON, HTML, terminal) and exits `130` instead of `0`, even with `--allow-partial` and whatever the thresholds say. To upgrade, treat `130` from a worker as "cut short" in scripts that check `$?`; upgrade workers before the master. (#423)
- **Breaking:** `--url-file` no longer gates every endpoint against one single-run baseline, and no longer saves only the last endpoint (#412). It rejects `--fail-on` or `--strict-config` without `--baseline`, a `--baseline` glob, the same file for both flags, URL-file entries with the same endpoint key under either flag, and a single-run file as the baseline, with exit 64. Per-endpoint baselines are supported instead (#425).
- **Breaking:** redacted URLs in reports now keep query parameter names and redact only each value (`/echo?ms=<redacted>&plain=<redacted>`), so endpoints that differ by query are distinguishable in the terminal, JSON, HTML, dashboard and `--url-file` summary. Names that do not look like identifiers, and bare parameters, show as `<redacted>`. Userinfo, `;params` and fragments are still removed, and log/traceback redaction is unchanged. Default names of unnamed scenario steps with a query change accordingly: update `step:` thresholds and baselines that name them, or give the step an explicit `name`. Upgrade a distributed master and its workers together. (#398)
- **Breaking:** command-line usage errors now exit 64 (sysexits EX_USAGE) instead of 2, so 2 means only a breached `--threshold` or an unsustainable `--autofind`. `compare`, `summary`, `har-import`, `openapi-import` and bad referenced inputs (`--baseline`, `--ca-bundle`, a missing output directory, HAR/OpenAPI files) also move from 1 to 64. To upgrade, treat 64 as "fix the command" in CI scripts that check `$?`. `compare --strict-config` with differing configs, and a `--baseline` that is missing when the run ends, stay 1. The GitHub Action's `verdict` for a `summary` usage error changes from `error` to `usage-error`. (#371)
- **Breaking:** the same file for two of `--baseline`, `--save-baseline` and `--json` (also through a symlink, `./` or a hard link) is now rejected with exit 64 before any request, with and without `--url-file`. The run used to be compared with itself, so the gate always passed, or `--json` replaced the baseline whatever `--save-baseline` decided. Save to a different file and move it into place when the run passes (delete the new file first, as a skipped save leaves an old one). A `--baseline` glob is now read before the save and before `--json` is written, so the current run is never part of its own average; a first run whose glob matches nothing yet exits 1 instead of 0, and still saves. In the GitHub Action this means that `save-baseline` and `results-file` must differ. (#432)

### Fixed

- **Behaviour change:** `--save-baseline` no longer replaces a good baseline with a run that did not complete. When the run was interrupted, every request failed, a worker crashed, an output file could not be written, or distributed workers were missing (without `--allow-partial`), the file is left as it was and stderr says `Baseline not saved to FILE: <reason>`. The exit code does not change. For a WebSocket run "every request failed" means that no socket opened, the rule that gives it exit 1; a run where only some handshakes failed is saved. A run that breached a threshold or regressed is still saved. This is the `--url-file` rule, now in every mode; `--url-file` also sees a crash hidden behind a threshold breach. (#431)
- A results or baseline file that exists but cannot be read (for example because of its permissions) now gives a one-line error and exit 64, as a malformed file does, in `compare`, `summary` and `--baseline`; it used to end in a `PermissionError` traceback. If it becomes unreadable during the run, the run exits 1 and the report and `--json` are still written. (#432)
- `Result.exit_code` is now 1 when a connection or virtual user crashed (an unexpected exception inside a worker), as the CLI's exit code already was; it used to be 0, with only a log line. A breached threshold still gives 2. The number is in the new `Result.crashed_workers` and in a `crashed_workers` key that `--json`, each `--url-file` endpoint and the saved baseline always carry. **Behaviour change:** a distributed master now exits 1 when a connection or virtual user crashed on one of its workers; it used to exit 0. A worker from before this change does not report crashes, so the master counts 0 for it. `schema_version` stays 1. (#433)
- `pywrkr.run()`/`arun()` and `run_multi_url` now check `ssl_config.ca_bundle` before the run starts, and a distributed worker also checks it for a `wss://` step, by the CLI's rule: only when verification is on and a target or scenario step with a literal URL is `https://` or `wss://`. A bad bundle raises `CABundleError` (`ca_bundle <path>: no such file`) before any request is sent. Before, a `wss://` step under an `http://` target crashed its virtual user with no request error counted, and `http2=True` against an https target raised a bare `FileNotFoundError`. Compatibility: library code that caught `FileNotFoundError` for a bad bundle with `http2=True` now gets `CABundleError`; a distributed worker now also refuses a config with a `wss://` step and a bad bundle. A bundle that the run would not open is still ignored. A step whose scheme comes from a template (`${d.url}`) is not seen and is still checked only when it runs. (#422)
- Ctrl-C or SIGTERM on a distributed master now stops the workers. The master sends each a `stop` message, waits up to 10 seconds for their partial results, merges them and exits `130`; a worker that does not answer is dropped with a warning. A worker that loses its master mid-run (a killed master, a second Ctrl-C, an old master) stops its load at once and exits `1`, instead of running to the end of its duration with nobody collecting the result. A worker from before this change ignores `stop`, and an old master ignores `interrupted`; the README lists the combinations. The worker's reported duration is the benchmark's measured one, not wall time including teardown. (#423)
- `--ramp-up` is now interruptible: a stop (Ctrl-C, SIGTERM, or a distributed master's stop) during the ramp ends the run at once instead of waiting out the delay between users and counting it in the duration. (#423)
- A distributed worker whose master resets the connection mid-run now exits `1` with a message, and a master whose worker dies between connecting and receiving its config now exits `1`; both used to raise `ConnectionResetError`. (#423)
- An averaged `--baseline` glob now takes every step and metric that any run recorded, not only those of the first file. Each step records how many runs it was averaged over (`step_stats.<step>.baseline_runs`), and compare notes a step missing from some runs. A step's error rate is pooled (total errors / total attempts). Baseline files whose configs differ from each other are reported, and fail with `--strict-config`. (#414)
- **Behaviour change:** a `step:` error_rate counted each failed HTTP request twice: 3 of 3 failed read as 50%. It is now errors / attempts during the run and from the results file, and `step_stats` records `error_rate`, `p75` and `p90`. Step `rps` during the run no longer counts errors twice, so it matches `requests_per_sec`. A step whose attempts all failed before a response (WebSocket handshake, header injection, template error) now appears in `step_stats` without latency fields, instead of being left out. `compare --fail-on` accepts `step:X.p75`, `.p90` and `.error_rate`. Re-check step error_rate thresholds tuned to the old values. `schema_version` stays 1. (#410, #411)
- A `--url-file` endpoint's `duration_sec` and `requests_per_sec`, in the JSON and the summary table, now use the benchmark's measured duration, as its threshold verdicts and a single run do, instead of wall time including reporting and exports. (#413)
- A run no longer drops the caller's signal handlers: after `run_benchmark`/`run_user_simulation` installs its SIGINT/SIGTERM handlers and removes them, the previous ones are restored (they used to be reset to `default_int_handler` and `SIG_DFL`, which lost a library caller's own SIGTERM handler and `asyncio.Runner`'s Ctrl-C handler). Follow-up to #397. (#389)
- A distributed master interrupted before any worker finished now writes the zero-request report and the `--json`/`--html-report` files with `interrupted: true` before exiting 130, as the README says; it used to write nothing. (#389)
- A failure while setting up a run (for example in backend creation) no longer leaves the interrupt relay task running. (#389)
- `pywrkr.run()`/`arun()` now validate the target URL as the CLI does and raise ValueError for a missing or unsupported scheme (including ws/wss), a missing host or an invalid port; an empty URL raises ValueError instead of TypeError. **Breaking:** the CLI now rejects a URL with no host or a bad port (`http://`, `http:///path`, `http://h:abc/`, `http://h:99999/`) with exit 64 instead of failing the run with exit 1. (#391)
- `--url-file` JSON now records the real `connections` (or `-u` users) on each endpoint, which was always `0`, and a `config` block per endpoint plus a shared top-level `config` without `url` and `url_host`. `schema_version` stays 1. (#399)
- **Breaking:** `compare` and `--baseline` (including `summary --baseline` and `summary --fail-on`) now reject a `--url-file` result with exit 64 and a message naming `jq '.endpoints[i]'`, instead of comparing the summed totals as if they were one run. Extract the endpoint to compare. Plain `summary` still accepts such a file, so the GitHub Action is unaffected unless its `baseline` or `fail-on` inputs are set together with `--url-file`. (#399)
- The HTML report's percentile chart shows p99.9 and p99.99 when the run recorded them, the README states that p99.9 needs 1,000 latency samples and p99.99 needs 10,000, and the `not measured` (`--threshold`) and `not evaluated` (`--fail-on`) output now says why a tail percentile is missing. (#390)
- **Breaking:** a `--fail-on` rule that cannot be evaluated now fails with exit 3. `pywrkr compare a.json b.json --fail-on 'step:checkout.mean > +20ms'` against runs with no `checkout` step used to print `[PASS] ... skipped` and `OK: all 1 rule(s) passed`, and exit 0; the same happened when a metric such as p95 was missing from a run. It now prints `[UNKNOWN]`, says how many rules could not be evaluated, and exits 3 (for a `step:` rule it lists the steps that run does have). This applies to `compare`, `summary` and the run-time `--baseline`/`--fail-on` gate, and a CI job that was green only because nothing was checked will turn red. It completes what the #213 entry claimed for `--fail-on`; `--threshold` already failed on an unmeasured metric. A relative rule against a baseline of 0 is no longer skipped: 0 to 0 is `+0.00%` and passes, and 0 to a non-zero value is `+inf%` or `-inf%` and fires when it goes in the rule's direction. (#379)
- Config warnings for an averaged `--baseline` glob no longer depend on which file comes first. A field on which the files disagree gives one `baseline files differ in ...` line, now ending with the current run's value, instead of also comparing the current run with the first file. A field that only later files recorded is now compared, so `--strict-config` can fail where it used to miss a mismatch. (#424)
- Malformed JSON and YAML passed to `--scenario` now produce a one-line error naming the file. If both parsers fail on a file with an unrecognized extension, the error reports both failures. A file that is not UTF-8 text is reported the same way, and one that cannot be read gives a usage error instead of a traceback. Library callers of `load_scenario` now get `ScenarioParseError` (a `ValueError`) where malformed YAML raised `yaml.YAMLError` and a non-UTF-8 file raised `UnicodeDecodeError`. (#380)
- A `NaN`, `Infinity` or out-of-range number in a results file no longer passes a `--fail-on` rule. It counts as not measured, so the rule is `[UNKNOWN]` and the exit code is 3, in `compare`, `summary`, the run-time gate and `--url-file` baselines, on either side. `summary --threshold` fails on such a value too. In an averaged `--baseline` glob, one such value makes that metric unmeasured. A results file whose `step_stats` is not an object of objects, or whose `baseline_runs` is not a positive integer, is now rejected with exit 64 before any request instead of ending in a traceback after the run. (#434)

### Security

- `compare`, `summary` and `--baseline` no longer print credentials from a baseline's `config.url_host`. pywrkr 1.6.0 recorded the target's `user:password@` there, and the config warning and the summary heading showed it in text, Markdown and JSON. The userinfo is now removed before comparing and printing, so a 1.6.0 baseline for the same host also no longer trips `--strict-config`. Baseline files saved by 1.6.0 from a URL with credentials still contain them: save new ones and rotate the password if the file was shared. (#434)

### Added

- `--save-baseline` and `--baseline` work with `--url-file`: one file with every endpoint (the `--json` document, now with a top-level `schema_version`), and one verdict per endpoint, paired by method and redacted URL, so reordering the file changes nothing. Endpoints that are new or removed since the baseline are reported (`NEW`, `REMOVED`, in every `--compare-format`) but do not change the exit code; `--strict-config` makes them exit 1. A run that was interrupted or had a failed endpoint does not replace the baseline file. The baseline is written like `--json` (a plain open and write), after the text is built, so a non-finite number leaves an existing file as it was. Entries that differ only in query values cannot be paired and are rejected with exit 64. `compare`, `summary` and the GitHub Action still take single-run files. (#425)
- `--json` records each `--threshold` verdict; `--url-file` names the endpoints that breached a threshold in its JSON and summary table (#400)
- `--threshold` and `summary --threshold` accept every `--fail-on` metric (median_latency, stdev_latency, total_requests, total_errors, total_bytes, transfer_rate, duration) and its aliases, plus `==` for counts and error_rate; a rejected expression lists the valid metrics and operators. (#392)
- `--threshold` (and `step:<name>` thresholds) accept `p99.9` and `p99.99`. They fail like other unmeasured metrics (`not measured`, exit 2) when the run had fewer than 1,000 / 10,000 latency samples. (#390)
- `Verdict.evaluated` (default `True`) and `Verdict.status`, and a `status` field (`"pass"`, `"fail"` or `"unknown"`) on each entry of `rules` in `compare --format json`. An unevaluated rule has `evaluated=False`, `regressed=True` and `status` `"unknown"`. `schema_version` stays 1. The Markdown output and the `summary` report mark such a rule with ⚠️. (#379)

## [3.0.0] - 2026-12-14

### Fixed

- `har-import` now says when it skips WebSocket (`ws:`/`wss:`) or `ftp:` entries. A recording of only such traffic used to fail with advice to change `--include-static`, `--domain` or `--exclude`; it now fails with `Skipped N of M HAR entries due to unsupported URL schemes (wss: N)` and says that only HTTP and HTTPS are supported. A recording that mixes them with HTTP(S) requests prints that line once as a warning, with the number of entries kept, and its output is unchanged. Only the scheme names and counts are printed, never the URLs. Browser pseudo-URLs (`data:`, `blob:`, `about:`) are still skipped without a message. (#393)
- **Breaking:** a run stopped by SIGINT or SIGTERM now exits 130, as the exit-code table already documented; it used to exit 0. The JSON, terminal and HTML reports mark it with `interrupted`. `--url-file` no longer hangs on a signal (it stops and writes the endpoints it finished), `--autofind` reports an interrupted ramp as inconclusive instead of a sustainable load, and the distributed master reports and exits 130 instead of a traceback. (#389)
- The pytest plugin's summary table now shows `FAIL` and `every request failed` for a benchmark in which every request failed; it printed `PASS` next to 100.00 % errors. `Result.passed` is unchanged and still covers thresholds only: use `Result.exit_code` (or `Result.all_failed`) for the CLI's verdict. The README library example now checks `exit_code`. `pywrkr_bench` still never fails a test by itself. (#388)
- The Jenkins report generator (`infra/jenkins/generate_report.py`) no longer loads Chart.js from a CDN. Its percentile and status-code charts are now drawn as inline SVG with `pywrkr.svg_charts`, so `report.html` works offline. It no longer crashes on a non-numeric status-code key or an unexpected percentile key, and percentile labels and run settings are now HTML-escaped. (#373)
- `--http2` (httpx backend): after many cancelled requests the next request could crash with `ValueError: semaphore released too many times` (a follow-up to #385, refs #377). The cause is in httpcore: cancelling the first request on an h2 connection while it sets up its stream slots leaves the slot count wrong. The error is now counted as a transport error named `H2StreamSlotError` in `error_types` (the pool is retired without closing running streams, and a response that was fully read is kept), and h2 connections whose set-up was cut off by a cancellation are retired. A raw h2 or anyio error that httpcore does not wrap (for example `SEND_SETTINGS in state CLOSED` on a connection that eviction had closed) no longer crashes the worker: it is retried once when nothing was sent, then counted as `H2ConnectionError`.
- `--http2` (httpx backend): `--timeout` is now a total per-request timeout, as on aiohttp, not a limit on each phase. A response that trickled its body in small gaps could run past `--duration` plus the 2 s stop grace and was cancelled without being counted, so a run where nothing succeeded reported 0 requests and exited 0. Such requests now time out by deadline + 1 s, or after `--timeout` with `-n`, and are counted as `TimeoutError`. The total covers connecting, waiting for a pool or h2 stream slot, the response headers and the body, and `-n` mode gets it too. It is enforced through httpx's own read timeout, shrunk to the time left, so the connection is torn down normally and no h2 streams leak. Cancelling the request is only a last resort, half a second later, and then the pool's connections are retired so leaked h2 streams cannot add up to the 100-stream limit and fail every later request. Every timeout on the httpx backend is now named `TimeoutError` in `error_types`, instead of `ReadTimeout`/`ConnectTimeout`/`PoolTimeout`. (#377)
- JSON, `Result` and `--url-file` endpoints gain `rps_per_second`: completed requests per whole second from run start, with zeros for idle seconds. The terminal and HTML timelines use it, so ramp-up and think time no longer move requests into earlier seconds. `rps_timeline` is unchanged and now documented as per-worker intervals. `schema_version` stays 1. (#372)
- `--autofind` now exits 1 when every step's requests all failed, 4 when only the export failed, and records `export_errors` per step and at the top level of its JSON (#376).
- Exit code 4 and `export_errors` now cover streaming and distributed runs. A failed `--export-interval` push (single-node or on the distributed master) is recorded as one aggregated `{"phase": "streaming"}` entry per endpoint and exits 4 even when the closing push succeeded; snapshots that were dropped or never delivered count too. The distributed master used to run no final export, so a dead collector gave exit 0 and `export_errors: []`. Final-export entries now carry `"phase": "final"`. (#375)

### Security

- Exception tracebacks in OTel export logs are now redacted. When the OTLP exporter raised an error, the OTel SDK's 'Exception while exporting metrics' traceback, and pywrkr's streaming debug tracebacks, could print the collector endpoint with its `user:pass@` userinfo and query-string tokens. The URL-redaction filter added in #369 now also redacts the formatted traceback and stack info, and is attached to the SDK's metrics export loggers. When a traceback is redacted, the raw exception object is removed from the log record, so handlers that read `exc_info` directly (for example Sentry) receive the redacted text only. (#378)
- Report outputs no longer write the raw target URL. The HTML report, the `--url-file` JSON report, the `--autofind` JSON file and the live dashboard's Target row now pass the URL through `loggable_url`, which drops `user:pass@` userinfo and replaces the query string, `;path` parameters and `#fragment` with a `<redacted>` marker, so tokens in a target URL no longer reach saved files or CI logs. The scheme-check error and the OpenAPI spec-fetch errors redact the URL the same way. Found while validating #359. In the `--url-file` JSON report each endpoint's `url` field is now redacted, so endpoints that differ only by query string look alike; the new 1-based `index` field on each endpoint (matching the `#` column of the text table) identifies it. Unnamed scenario steps, whose default name embedded the raw path, and the pytest plugin's failure messages are redacted too, and `;params` are now removed per path segment (later segments are kept). The default names of unnamed scenario steps whose path contains `?`, `;`, `#` or `@` userinfo have changed (the query is now `?<redacted>`, and so on), so a `step:` threshold or a baseline that refers to such a name needs updating, or the step should be given an explicit `name`.

### Changed

- Distributed workers no longer export to OTel/Prometheus; the master exports the merged cluster result (tagged `role=master`) after the run, even without `--export-interval`. Previously each worker pushed its own partial, untagged stats, duplicating or colliding with the master's series. Progress reporting to the master is unchanged. Upgrade the master and its workers together: a new worker with an old master exports nothing, and the old master exports no final result, and an old worker with a new master still pushes its own series, duplicating the master's. (#375)
- A failed OpenTelemetry/Prometheus export now exits **4** instead of 1, and only when nothing else fired: the precedence is 2 (threshold) > 3 (regression) > 1 (failed run) > 4 (export failed) > 0, applied in one place (`pywrkr.exit_codes.combine_exit_codes`) for HTTP and WebSocket runs, so an export failure no longer hides a breached threshold behind the same code as a failed benchmark. The exports now run before the report is printed, so the warning (`WARNING: metrics export failed (...)`) is in the footer and the `--json` file records it; the report is still printed in full. CI that checks `!= 0` is unaffected; CI that checks `== 1` must also accept 4. `pywrkr summary` exits 4 with the verdict `export-failed` for a results file with export errors (when no threshold or regression fired), and the GitHub Action fails on that verdict unless `soft-fail` is set. The README documents all exit codes. The exporters' error logs and the OTel SDK's own retry warnings now redact the endpoint (userinfo and query string). `--url-file` runs combine the endpoints' exit codes with the same precedence, and the combined JSON carries `export_errors` (per endpoint and at the top level). (#360)
- **Python 3.10 is no longer supported**: `requires-python` is now `>=3.11`, and Python 3.14 is added to the supported versions. The CI test matrix now mirrors what users of the latest OS releases actually run instead of every minor version: Ubuntu 26.04 LTS's python3 (3.14) on `ubuntu-latest` and Homebrew's python3 (3.15) on `macos-latest`, since macOS 27's bundled `/usr/bin/python3` is 3.9.6. The other single-version CI jobs moved from 3.12 to 3.14. The GitHub Action fails with a clear error when the runner's `python3` is older than 3.11. The `security` extra installs `pip-audit` unconditionally, and the regex-shape checks use `re._parser` directly instead of falling back to the deprecated `sre_parse`.

### Added

- The HTML report (`--html-report`) gains a Run details block: pywrkr version, mode (now including scenario/WebSocket), connections/users, threads, timeout, keep-alive, success rate, total transfer, latency min/max/mean/median/stdev, HTTP version mix, tags, and rate/profile and correlation counters when set. A run where every request failed shows a banner, and failed metrics exports show a warning. Every value in the report is now HTML-escaped. (#374)
- `export_errors` in the `--json` results (always present; `[]` when no export failed or none was configured; each entry is `{"exporter", "endpoint", "error"}` with the endpoint redacted) and `Result.export_errors` in the library, whose `exit_code` now also returns 4. New module `pywrkr.exit_codes` with the `EXIT_*` constants and `combine_exit_codes`. (#360)
- Reports say what was benchmarked and when. The terminal summary gains a `Target:` line (redacted URL) and, when responses were received, an `HTTP Versions:` line. The JSON gains `pywrkr_version`, `started_at` (ISO-8601 with UTC offset, captured at run start; also per endpoint in `--url-file` reports), `successful_requests`, `successful_requests_per_sec` and, in `config`, `url` (redacted), `keep_alive`, `threads` and `timeout_sec`. The HTML report's timestamp is the run start with its offset. `compare --strict-config` now also checks `keep_alive`, `threads` and `timeout_sec`; baselines without them still compare cleanly. All additions are additive: `schema_version` stays 1 and `requests_per_sec` keeps its meaning. `Result.to_dict()` carries the same keys. (#359)
- A `yaml` extra (`pip install 'pywrkr[yaml]'`) for YAML scenario files and YAML OpenAPI specs; `all` includes it. The missing-pyyaml error now names it. (#340)

### Changed

- `--otel-endpoint` without the `otel` extra and `--live` without the `tui` extra are now startup errors (exit 2) that name the extra to install. Before, the benchmark ran first and only then reported that the export failed or that the dashboard had fallen back to plain progress, so the result looked complete when it was not. (#340)

### CI

- The container image's Python dependencies are pinned by version and sha256 in the committed `requirements-image.txt` (compiled from `pyproject.toml` with the image's extras, for the image's Python 3.13 on musl) and installed with `pip --require-hashes --only-binary :all: --no-deps`; the locally built pywrkr wheel is installed with `--no-deps`, `pip check` fails the build if an installed package's requirements are unmet, and a test fails if a direct dependency of pywrkr or of the image's extras is missing from the file. A rebuild of the same commit therefore installs the same packages, and anything the index serves that is not the pinned artifact is refused. The published image now carries an SPDX SBOM per platform listing those packages, since the build provenance names only the base images. (#342)

- The container image now installs the `http2`, `otel`, `tui` and `yaml` extras, so `--http2`, `--otel-endpoint`, `--live` and YAML scenario files work inside it; before, it carried the base wheel only. The image check imports each extra's packages in the built image. (#340)

- The container image is now built and published for `linux/arm64` as well as `linux/amd64`, so `docker pull` works on Apple Silicon and other arm64 hosts without `--platform`. Every tag on both registries is a manifest list holding both platforms; the base image stays pinned by the same multi-platform digest, and the build-provenance attestation names the pushed index. Each platform is built and run through the image check (non-root, health check, writable working directory) before anything is pushed; the arm64 check runs under QEMU. (#339)

### Fixed

- Malformed input is now refused with exit 2 and a clear message instead of running silently (#361):
  - `-A/--basic-auth` without a `:` (it sent `Authorization: Basic` for a user with no password). `user:`, `:pass` and `user:pa:ss` stay valid. The message never echoes the value.
  - `-v/--verbosity` outside 0-4 (`-v 99`, `-v -1`). `-v 0` and `-v 1` are both quiet; the help and README now say so.
  - A URL with whitespace or a control character, in the positional URL, `--url-file`, a scenario `base_url` or a literal scenario step path. A tab or newline was dropped silently and a space was re-encoded, so the run hit a different URL than the one typed. The message gives the position only, never the URL.
  - `--url-file` lines with text after the URL (`http://h/a b` was truncated to `/a`). The format is `[METHOD] URL`; write a space as `%20`.
  - `har-import` and `openapi-import` now percent-encode spaces and control characters in the URLs and paths they write, so their output loads under the new rules.
  - `pywrkr.run()`/`arun()` raise `ValueError` for the same inputs, and a distributed worker refuses them in a master config.
  - **Breaking:** `-v` above 4, a colon-less `-A`, whitespace in URLs and trailing text on `--url-file` lines used to run and are now rejected.

- An unwritable `--json`, `--csv` or `--html-report` path, and a bad `--ca-bundle`, now end in a one-line error instead of a traceback. A missing parent directory is refused before the run starts (exit 1). A write that fails after the run prints `Error: cannot write <kind> to <path>: <reason>` on stderr, keeps the report on stdout, still writes the other outputs, and exits 1; a threshold breach (2) or baseline regression (3) keeps precedence, where before the traceback lost it. This covers single-URL, `--users`, `--url-file`, `--autofind`, WebSocket and distributed-master runs; `--url-file` now writes the combined JSON once instead of once per endpoint. `--ca-bundle` (or `PYWRKR_CA_BUNDLE`) that is missing, a directory, unreadable or not a CA bundle exits 1 with `Error: --ca-bundle <path>: <reason>` when the run has an https/wss target and verification on; it is still ignored for http targets or without `--ssl-verify`. A distributed worker refuses such a bundle under the same condition, `openapi-import` reports it as a spec error, and `pywrkr.run` raises the new `CABundleError`. `print_results` now returns whether the outputs were written, and `run_multi_url`/`run_autofind` raise the new `OutputWriteError` (an `OSError` carrying `.result`). (#358)

- `--html-report` is now fully self-contained. It loaded Chart.js from `cdn.jsdelivr.net`, so all five charts were empty when the file was opened offline (a CI artifact, an air-gapped host, an emailed report). The charts are now inline SVG generated by the new dependency-free `pywrkr.svg_charts` module; the report has no script and no external reference except the footer link. Behaviour change: the Chart.js animation and legend toggling are gone; each bar, point and slice shows its value as a hover tooltip instead. (#362)

- `--duration` is now enforced in `--rate` and traffic-profile mode. Workers checked the deadline only before `RateLimiter.acquire()`, which slept with no deadline, so `--rate 20 -d 5` ran 5.45 s and sent 110 requests, `business-hours -d 3` ran 10 s, and `-c 100000 -d 1` ran 23 s. The rate limiter now refuses a slot at or past the deadline (without reserving it) and wakes on stop, all workers share one deadline, and a wall-clock task stops the run at the deadline; a request still in flight at the deadline times out by deadline + 1 s and is counted as a timeout error, as before. The distributed master now reports the workers' measured duration rather than the configured one. (#356)

- Library callers of `run_user_simulation` without a `duration` now stop at the documented 60 s default; before, the workers ran until stopped. (#356)

- A run in which every request fails now exits 1 in single-URL mode, in distributed mode (master), and for `Result.exit_code` and the pytest plugin, even with no threshold. Before, only `--url-file` did this; a single URL against a dead target (connection refused, DNS failure) exited 0, so `pywrkr <url> && deploy` passed. Behaviour change: an endpoint that always answers 4xx/5xx now exits 1 too. Thresholds (2) and baseline regressions (3) keep precedence. `Result.passed` stays threshold-only; the new `Result.all_failed` property reports the condition. The terminal report gains a `Success Rate` line. In scenario runs, Total Requests now includes steps aborted before sending (template errors, header injection, failed `ws:` steps), and errors are counted per failed attempt instead of once per iteration, so Total Errors can no longer exceed Total Requests. As a result, `error_rate` and `rps` thresholds in scenario mode may shift: aborted steps now count as attempts, and errors are charged per attempt. WebSocket mode is not changed. (#357)

- Floor `filelock` at 4.3.0 (locked 4.3.3) in `uv.lock`, via the `[tool.uv]` constraint, for the 30 advisories published on 2026-12-08 that affect filelock before 4.3.0 (for example GHSA-5qxg-3g64-7g62). filelock is a transitive dependency of `pip-audit` in the `security` extra; pywrkr itself does not import it.

- The container image's working directory is now `/home/pywrkr`, the runtime user's home, instead of the base image's `/`, which the non-root user cannot write to. A relative `--json`, `--csv`, `--html-report`, `--save-baseline` or `--output` path failed with `PermissionError` after the benchmark had run; it now lands in the working directory. The image check in `docker-publish` runs the built image with `--json results.json` and fails if no report is written, and the README shows the mount-and-work (`-v "$PWD:/w" -w /w`) pattern. (#341)

### Removed

- The deprecated package-level aliases `pywrkr.worker`, `pywrkr.user_worker`, `pywrkr.scenario_worker`, `pywrkr.show_progress`, `pywrkr.make_url`, `pywrkr.LiveDashboard` (import them from `pywrkr.workers`) and `pywrkr.create_trace_config` (from `pywrkr.backends`). They had warned with a `DeprecationWarning` since the public API landed (#194); accessing them now raises `AttributeError`. Nothing in `pywrkr.__all__` changes.

## [2.0.0] - 2026-11-09

### Added

- `--worker-wait-timeout SECONDS` (or `PYWRKR_WORKER_WAIT_TIMEOUT`, or `run_master(..., worker_wait_timeout=)`) sets how long a distributed master waits for its `--expect-workers` workers to connect before giving up and exiting 1. The default stays 300 s; the timeout message now names the window it waited. (#322)

### CI

- The container image is now published to Docker Hub as well as to GitHub Container Registry: `docker.io/ryabikov/pywrkr` carries the same tags (`latest`, the release version, the minor line and the commit SHA) as `ghcr.io/kurok/pywrkr`. The Docker Hub steps need the `DOCKERHUB_USERNAME` and `DOCKERHUB_TOKEN` repository secrets (a Docker Hub access token with Read & Write on the repository); without them the Docker Hub steps are skipped and the GitHub Container Registry publish still happens. The workflow can also be run by hand (`workflow_dispatch`), with an optional `tag` input for an extra tag, so an agent can publish a build on demand. The published image carries a SLSA build-provenance attestation on both registries, naming every tag of both and pinning the two digest-pinned build inputs. (#332)

- Pull-request-triggered workflows no longer hold write-scoped tokens. `docker-publish` builds and checks the image on a pull request in a read-only `build-pr` job; only the `build-and-push` job, which never runs for a pull request, gets `packages`, `id-token` and `attestations` write. `sanitize-pr-description` is read-only by default and edits a description only for pull requests from this repository's own branches. The posture is in `SECURITY.md` and enforced by `tests/test_workflow_permissions.py`. (#308)

### Changed

- An `extract` rule of source `regex` now searches only the first 8,192 characters of the response text, so a value that appears only further into a large body is no longer extracted, and on a body longer than that a pattern with a negative lookahead, backreference, conditional, atomic group or possessive repeat fails as undecided; use a `json` rule there. See **Security**. (#314)
- An `https://` or `wss://` run without `--ssl-verify` (any scheme case, including every `--url-file` target) now prints a one-line note that the target's certificate is not verified, which is still the default. The stronger credentials warning now also fires for credential-looking headers, both from `-H` and from scenario steps (`Authorization`, `Cookie`, `X-API-Key`, `X-Auth-Token`, `Api-Key` and anything containing auth, token, secret, cookie or api-key), and for `user:pass@` in a target URL; before, it fired only for `-A` and `-C`. Target URLs in pywrkr's own log lines ("Running benchmark", "Running user simulation", "Autofind", the worker's "received config" and link-local warnings, and the multi-URL endpoint and 100%-errors lines) and in the multi-URL summary table now drop any `user:pass@` and redact the query string, path parameters and fragment. The JSON `url_host` no longer includes userinfo. The README states that `--worker-secret` authenticates the distributed channel but does not encrypt it, and that response bodies are held in memory unless `--no-read-body` is used; the infra READMEs say `PYWRKR_ROLE` is a label pywrkr never reads. (#309)
- `assert_body_regex` and the `assert_header` regex form now search only the first 8,192 characters of the response text, so a pattern that matched only further into a large body now fails, and a pattern whose answer could depend on the cut fails as undecided on a longer body. Use `assert_json` or `assert_body_contains` for large responses. See **Security** for why. (#306)
- `pip install pywrkr[security]` on Python 3.10 no longer installs `pip-audit` (it still installs `bandit`): pip-audit's file cache needs `filelock`, and no filelock release that fixes GHSA-8mx5-7m5m-r77g supports 3.10. Use Python 3.11+ to run pip-audit. (#312)
- **Breaking:** `pywrkr --master` on a non-loopback `--bind` — including the default `0.0.0.0` — no longer starts without a worker secret, and `run_master(...)` raises `ValueError` for that case. To upgrade, set the same `PYWRKR_WORKER_SECRET` (or `--worker-secret`) on the master and every worker, or bind a local-only master with `--bind 127.0.0.1`. (#303)
- **Breaking:** `pywrkr --worker` pointed at a non-loopback master no longer connects without a worker secret, and `run_worker_node(...)` returns 1 for that case. Set the same `PYWRKR_WORKER_SECRET` on the master and every worker, or run both against `127.0.0.1`. (#304)
- **Terraform upgrade:** the single-region stack takes a sensitive `worker_secret` variable, store it in an SSM SecureString and hand it to the master and every worker as `PYWRKR_WORKER_SECRET` through the container `secrets`; left `null`, a random secret is generated per deployment. **The principal that runs terraform now needs SSM parameter permissions on `parameter/pywrkr-*`** (see the updated policies in `infra/README.md` and `infra/multi-region/README.md`), and `terraform init` pulls two new providers, `hashicorp/random` and `hashicorp/time`. The execution role gets `ssm:GetParameters` on that one parameter only; the secret never appears in the task definition, so `terraform plan` keeps showing container-definition changes. (#303 The multi-region stack instead reads a SecureString the operator creates per region, and keeps its state in S3: see **Security** (#315) and `infra/multi-region/README.md`.

### Fixed

- `har-import --domain localhost:8080`, the address a local recording is made against, matched nothing because the filter compared hostnames without the port, so every entry was dropped. A `host:port` value now matches that host on that port (a URL without a port counts as 80 / 443); a bare host still matches any port, as before; a pasted URL such as `http://localhost:8080/` is accepted, and one without a port means its scheme's default (`https://example.com` is port 443); hosts compare case-insensitively and without a trailing dot; an IP address matches only itself (IPv6 in any spelling, so `0:0:0:0:0:0:0:1` is `[::1]`), not as a suffix; and an invalid port, a missing host, an empty value, or a bare value with `/`, `?` or `#` in `--domain` is an error, and a value carrying `user:password@` is refused without being echoed rather than a silent no-match. `example.com` and `example.com:80` now count as one host for the multi-host check (entries with different userinfo still do not, so credentials in one URL are never replayed on the others). When `--domain` is what left nothing, the error names its values and the recording's hosts. (#323)
- `--otel-endpoint http://collector:4318`, the shape the README documents, posted metrics to the collector's root, which a standard OTLP/HTTP collector answers with 404, and the run still reported success. A URL with no path now gets the `/v1/metrics` signal path; a URL with a path is used as given. A batch that is not delivered (refused by the collector, or an exporter error the SDK swallows), an export that sends nothing, and an endpoint that is not an `http(s)://` URL now make the OTel export report failure, as the Prometheus export already did, instead of returning success because the SDK's `force_flush()` does or aborting the run. (#318)

### Security

- The multi-region stack kept its Terraform state in a plain file in the Jenkins workspace, and that state held the master/worker HMAC secret it generated, which lets a reader register as a worker, receive the run's credentials and forge its result. The state is now in S3, encrypted and locked (an empty `backend "s3" {}` configured at `terraform init`, as in the single-region stack), and the pipeline cleans its workspace after every run. The secret is no longer a Terraform resource: the operator creates one SSM SecureString per region and Terraform reads only its ARN and version, without decrypting it. `removed` blocks keep an existing deployment's parameter, the `worker_secret` variable now rejects a value with a pointer to the new steps, the minimum Terraform version is 1.7, and `infra/multi-region/README.md` documents the setup and the upgrade. (#315)
- Scenario `extract` rules of source `regex` are bounded like the assertion regexes (#306): they search only the first 8,192 characters of the server's response, and a nested-repetition pattern such as `(a+)+` logs a warning naming the variable when the scenario loads. On a longer body a rule fails as undecided rather than extracting a possibly wrong value when its pattern is cut-dependent (the assertion rules) or when the match in the first 8,192 characters differs from the match in the first 16,384 — a capture cut short at the window's end, or a greedy one that backtracked onto an earlier match. The check is bounded: if matching reads past the first 16,384 characters (a greedy repeat or a lookahead that runs that far, even from a match starting near the 8,192 mark), the value can still differ from the whole-body one. Both paths share one bounded search in `pywrkr.user_regex`. (#314)
- Scenario assertion regexes are bounded: `assert_body_regex` and the `assert_header` `{regex: ...}` form now search only the first 8,192 characters of the server's response text, the same bound `har-import` uses for URLs, so a match further in no longer satisfies the assertion. When the text is longer and the result could depend on where it was cut (a negative lookahead such as `(?!.*ERROR)`, a lookahead testing the end such as `(?=[^E]*\Z)`, a backreference, conditional, atomic group or possessive repeat, a lookahead inside a lookbehind, or an end anchor or word boundary in a match that runs up to the cut), the assertion fails as undecided instead of passing. The limit bounds linear and quadratic patterns, not cubic or exponential ones; the warning covers the common exponential shape. A pattern that nests an unbounded repeat inside another repeat, such as `(a+)+` or `(.*,){3}`, logs a warning naming the step when the scenario loads. The response comes from the server under test and the match runs on the event loop with no timeout, so a hostile body could stall the worker. (#306)
- The release pipeline no longer resolves its Python build inputs from the index at release time: `build`, `setuptools`, `wheel` and their dependencies are pinned by version and hash in `requirements-build.txt`, the PyPI build runs `python -m build --no-isolation` on Python 3.12, and the Auto Release version check installs the package with `--no-build-isolation --no-deps` and reads its version from the package metadata. The published artifact is now a function of the tagged source and those pins; trusted publishing, the `pypi` environment and the artifact hand-off are unchanged. (#307)
- Floor `msgpack` at 1.2.3 (locked 1.2.4) for GHSA-j586-36cw-2gc2 and `filelock` at 4.2.1 (locked 4.2.4) for GHSA-8mx5-7m5m-r77g in `uv.lock`, via `[tool.uv]` constraints. (#312)
- Unauthenticated distributed master closed (see **Changed**): previously any peer that reached a non-loopback master's port was admitted, received the run's basic-auth, headers and body, and could submit a fabricated result that passed `--threshold` with no load sent. A loopback master is unchanged. (#303)
- Unauthenticated distributed worker closed (see **Changed**): previously a worker took its config from whatever answered on the master address and sent the requests it described, with that peer's headers, to any URL. A worker now also refuses a config whose target or metrics endpoint is not `http(s)://` (the CLI's own scheme check) or whose scenario `ws:` step is not `ws(s)://` / `http(s)://`; it refuses a traffic profile that names a file (`csv:<path>`) instead of opening it, and warns on a link-local or cloud-metadata host. A config that fails to parse now returns 1 with an error reply, which names only the error type, instead of a traceback. (#304)
- `har-import` now also warns about credentials in request bodies, which it copies into a `--format scenario` file verbatim. Credential-shaped JSON keys at any depth, URL-encoded form fields (recognised by MIME type or by shape) and multipart part names are named in the same warning as credential headers and query parameters; a body whose text mentions a password, secret, token, API key, credential or bearer token (XML, plain text, or a JSON string value). Inside a long base64-like run (standard or URL-safe), a word counts only when it is written like a word and set apart by `-`, `/`, `+`, `_`, `=`, the run's edge, or for words of five or more letters a camelCase boundary, as in `reset-password/<token>` or `resetPassword/<token>`, so random base64 does not trip it is counted. Header, query, form and JSON names now share one rule: the substring match `token|key|secret|password|sig` run on the name with separators removed, plus `pass`, `pwd`, `credential`, `jwt`, the whole segments `sid`, `otp`, `bearer` and `authorization`, session ids (`PHPSESSID`, `session_id`, `connect.sid`) and a trailing `pin`/`auth` — so `passWord`, `pass1`, `newpwd`, `sign` and `apikeys` count. It stops flagging a name only where an ordinary word from an explicit list (`_ORDINARY_WORDS`, e.g. `monkey`, `keyword`, `design`, `signup`, `assignee`, `sortKey`, `cacheKey`, `idempotencyKey`, `public_key`, `passport`, `max_tokens`, `token_count`, `pageToken`, `tokenizer`) lines up with the name's own word boundaries, so `common_key`, `presignedUrl` and `login_by_password` still count. A bare query or form part with no `=` that looks like a credential is reported as `<unnamed field>`, as is any name that looks like a value, so the warning avoids printing token-like values; `--format url-file` no longer warns about headers and bodies it does not write. It still warns only and never strips the value. A JSON body nested deeper than 200 levels is kept as a string, so the import no longer crashes with `RecursionError`; a non-string `postData.text` or `mimeType` is passed through unscanned, as before. (#305)

### Docs

- The sample outputs in `examples/` were made before the CLI began logging at `WARNING`, so they showed a run-configuration preamble (`Running benchmark`, `Method`, `Rate Limit`) the tool no longer prints, and JSON files without `schema_version`, `config`, `http_versions`, `extract_failures`, `template_errors` and `rps_timeline`. They are regenerated by the new `examples/regenerate.py`, which runs the README's commands against a local server; `examples/README.md` says the run configuration is now in the JSON `config` object, and `tests/test_examples.py` fails when the JSON keys or the report's sections drift from the shipped files. (#329)

### Tests

- The export paths are tested against a collector-shaped receiver (`tests/collector_fixture.py`) that serves only `POST /v1/metrics` and `POST /metrics/job/<job>` and 404s every other path, with a switch to refuse those too: the OTel and Prometheus exports must reach it and must report failure when it 404s, and a CLI run with `--otel-endpoint http://127.0.0.1:<port>`, the documented base-URL shape, must deliver its metrics. A permissive mock is what let #318 pass its tests. (#320)
- Certificate verification is now exercised against a real TLS handshake: `tests/test_tls.py` generates a throwaway test CA and a `127.0.0.1` server certificate with `openssl` per run (nothing is checked in) and drives the default aiohttp backend through it: `--ssl-verify` with the right CA, without a CA, with the wrong CA and against the wrong hostname (each must fail on certificate validation specifically), credentials arriving over verified TLS, the unverified default, and `PYWRKR_SSL_VERIFY` / `PYWRKR_CA_BUNDLE` through both `SSLConfig.from_env` and the CLI. (#321)

## [1.6.0] - 2026-09-11

### Added

- **Scenario correlation**: scenario steps take an `extract` block that binds response values to variables (`json` JSONPath, `regex` capture group, or response `header`), and later steps reference them as `${var}` in the path, header names/values, and body — including inside nested JSON bodies. Variables are scoped per virtual user and cleared at the start of every iteration, so authenticated flows (login → token → API call) are now testable without cross-user leakage. (#185)
- Scenario-level `on_extract_failure` (`abort_iteration` | `continue`) and `on_template_error` (`abort_iteration` | `keep_literal`) control what happens when a rule yields nothing or a `${var}` is unbound. Failures surface as `extract_failures` / `template_errors` in JSON output, as `Extract Failures` / `Template Errors` in the terminal summary, and as distinct `ExtractFailure: ...` / `TemplateError: ...` keys in the error distribution. (#185)
- New `pywrkr.templating` module with the substitution engine, the in-house dotted JSONPath subset, and one compiler per extraction source — exported from the package root (`substitute`, `apply_extractors`, `compile_json_extractor` / `compile_regex_extractor` / `compile_header_extractor`, the data-driven `compile_extractor` dispatcher, `Extractor`, `TemplateError`, `ExtractError`). Regexes and JSONPaths are compiled when the scenario file loads, so typos are reported as validation errors rather than per-request failures. No new runtime dependencies. (#185)

- **Per-VU cookie sessions**: in user-simulation and scenario modes each virtual user keeps its own cookie jar, so `Set-Cookie` is stored and replayed for that user across steps and iterations — cookie-session logins are now testable, and N virtual users present as N distinct clients instead of one anonymous loop. Because a cookie jar normally refuses to store cookies for a bare IP host, pywrkr detects an IP literal in the target URL and opens the jar for it, so `http://127.0.0.1:8080` targets behave like named hosts. (#186)
- `--no-session-cookies` ignores `Set-Cookie` entirely, leaving only the static `-C` cookies — the behaviour to keep when benchmarking a cache or CDN layer. Scenario-level `session: fresh_per_iteration` (default `persistent`) empties the jar at the start of each iteration so every pass is a new visitor. Static `-C` cookies travel in the request header rather than the jar, so they are unaffected by either setting and are still sent on every request. Plain connection mode (`-c`/`-d`) keeps its existing jar behaviour. (#186)

- **Data-driven testing**: a scenario's `data` block (or `--data NAME=FILE`) declares named CSV/JSON data sets, and each virtual user draws one row per set at the start of every iteration, referenced as `${dataset.column}` in the path, headers, or body. Strategies `loop` (default), `sequential`, `random`, and `unique` are selected per set via `strategy:` or `--data-strategy NAME=STRATEGY`. Row cursors are shared across users, so `unique` is unique for the whole run rather than per user; in distributed mode the master hands each worker a disjoint slice so that still holds across nodes. `unique` capacity is checked before the run starts, so a data set too small for the requested load is a startup error instead of a quietly short run. (#187)
- **Built-in template functions** usable anywhere `${...}` works: `${uuid()}`, `${randint(lo,hi)}`, `${randstr(n)}`, `${counter()}` / `${counter(name)}`, and `${now()}` / `${now(unix)}`. Counters are run-wide and strictly monotonic. Unknown functions, bad arities, and nonsense arguments (`${randint(9,1)}`) are rejected when the scenario file loads, naming the step — as are `${dataset.field}` references to a field the data file does not have. No new runtime dependencies. (#187)

- **Rich per-step assertions**: scenario steps gain `assert_body_regex`, `assert_json` (JSONPath → expected value, or `"*"` for "must exist"), `assert_header` (exact string or `{regex: "..."}`), and `assert_max_latency` (`500ms` / `1.5s` / `250us`), alongside the existing `assert_status` and `assert_body_contains`. `assert_json` reuses the JSONPath subset that `extract` already implements, so the two never disagree. Bad regexes, unsupported JSONPaths and nonsense durations are rejected when the scenario file loads, naming the step. (#188)
- A failed assertion counts the request as one error however many rules broke, and each broken rule gets its own key in the error distribution — keys named after the *rule*, so a per-request latency or payload value cannot mint a fresh key per request and overflow the breakdown. The observed value is logged at `-v 2` instead. Assertion failures count toward `error_rate` thresholds. (#188)
- **Per-step reporting** for scenario runs: a table of count, errors, req/s, p50/p95/p99 and max per step in the terminal (the `PER-STEP LATENCY` section is now `PER-STEP BREAKDOWN`), the same blocks under the existing `step_stats` key in `--json`, and a per-step table in `--html-report`. Per-step errors merge across workers in distributed mode like the global stats. (#188)

- **HTTP/2 support** via a pluggable client backend (`--http2`, `pip install 'pywrkr[http2]'`). The worker loop, stats and reporting now talk to a `Backend`/`BackendSession` interface with two implementations: aiohttp (default, unchanged) and httpx (HTTP/2). Every mode works on both — duration, `-n`, `-u`, `--rate`, traffic profiles, scenarios with correlation and feeders, thresholds, and baseline comparison. The abstraction also leaves room for an HTTP/3 backend without another refactor. (#189)
- The negotiated protocol is reported rather than assumed: a `NEGOTIATED PROTOCOL` section in the terminal summary, `http_versions` counts in JSON output, and a loud warning when `--http2` fell back to HTTP/1.1 because the server only offered it. Over `https://` the protocol comes from ALPN; over `http://` HTTP/2 is used with prior knowledge (h2c). Note that `-c` bounds concurrent *streams* under HTTP/2, not connections. (#189)
- `--latency-breakdown --http2` degrades honestly: the HTTP/2 backend has no hooks for the DNS, TCP and TLS phases, so those are **omitted** from the breakdown rather than reported as zero, and connection-reuse counts are omitted too (under h2 they would describe one connection carrying many streams). `LatencyBreakdown` gained an `available` field to carry which phases a sample actually measured. (#189)
- Distributed workers honor `--http2`; a worker without the extra installed refuses the run and reports why, instead of quietly contributing HTTP/1.1 load to a result labelled HTTP/2. (#189)

- **WebSocket benchmarking**: a `ws://` or `wss://` URL switches modes automatically. `-c` becomes concurrent sockets, `-d` how long to hold them, and `--ramp-up` staggers the handshakes so a connection storm has the shape you asked for. `--ws-message` (repeatable, cycled) sends payloads on a schedule set by `--ws-message-interval`; `--ws-expect-reply` pairs each send with the read that answers it and reports round-trip latency. Handshake latency, RTT, messages/bytes in and out, connection open/fail/drop/reconnect counters and peak concurrency are reported in the terminal, in `--json` under a documented `websocket` block, and in the HTML report. Percentiles, `--threshold`, the exit-code contract, `pywrkr compare` and the OTel/Prometheus exporters all work unchanged. No new dependencies — aiohttp already ships a WebSocket client. (#190)
- Which number the thresholds gate on is stated rather than implied: with `--ws-expect-reply` the run's latency is the message round-trip, without it the handshake, and `websocket.latency_metric` says which. Handshake and round-trip latency are *also* always reported separately — a service that connects instantly and answers slowly and one that does the reverse are different problems that a single latency line cannot tell apart. `websocket.primary_metric` does the same for what `requests_per_sec` counts. (#190)
- **Scenario `ws:` steps** for mixed HTTP/WebSocket flows: the socket opens on the same session as the HTTP steps around it, so it inherits their cookies, and `${var}` correlation crosses the protocol boundary (log in over HTTP, subscribe with the extracted token over WebSocket). `send` is templated, `expect_message_contains` scans every arriving message rather than only the first — a subscription confirmation routinely arrives behind a welcome frame or a heartbeat — and its text feeds the step's `extract` rules. `hold` keeps the socket open afterwards, counting what the server pushes. These steps survive the distributed wire protocol. See `examples/scenario-websocket.json`. (#190)
- Every socket is closed with a close frame, on normal completion and on `Ctrl-C`, so a run does not leave a server holding thousands of half-open connections. `close.unacknowledged` counts sockets whose close the peer never answered, so a server that does not read its sockets is visible rather than a silent zero. Teardown is excluded from the reported duration: waiting on an unresponsive peer is not load, and counting it would deflate every rate derived from it. (#190)
- HTTP-only flags (`-m`, `-b`, `-n`, `-u`, `--rate`, `--http2`, `--latency-breakdown`, …) are rejected against a `ws://` target rather than silently ignored, as are `--ws-*` flags on an http:// target and HTTP-only keys on a `ws:` step. `--autofind`, `--master` and `--url-file` are rejected outright; distributed WebSocket mode is a documented follow-up. `wss://` shares the `https://` TLS path, so `--ssl-verify` and `--ca-bundle` behave identically. (#190)

- **Baseline comparison & regression detection**: `pywrkr compare baseline.json current.json --fail-on "p95 > +10%"` diffs two `--json` result files and gates on the deltas, so a CI job can fail on *relative* change instead of an absolute threshold that is either too loose to fire or too tight not to flake. `--fail-on` rules accept relative (`+10%`) or absolute (`+50ms`, `+0.5`) deltas in either direction, over every metric in the JSON schema — percentiles, `rps`, `error_rate`, latency stats, transfer rate, and per-step metrics as `step:<name>.<field>`. Output as a human table (default), `--format markdown` for pasting into a PR comment, or `--format json` for a machine-readable verdict. Exit codes: 0 no regression, 3 a rule fired, 1 usage/schema error. (#191)
- The same gate runs inline on the main command via `--baseline` / `--fail-on` / `--save-baseline`, turning a three-step CI recipe into one invocation. An absolute `--threshold` breach (exit 2) keeps precedence over a relative regression (exit 3). Works in distributed mode too, applied to the merged cluster result rather than per worker. (#191)
- JSON output gains `schema_version` and a `config` snapshot (mode, connections, users, duration, request count, rate, target host). `compare` warns when two runs used different load shapes — comparing a 10-user run to a 1000-user baseline is meaningless — and fails on the mismatch with `--strict-config`. Files written before `schema_version` existed are read as version 1. (#191)
- `--baseline` accepts a glob (`'baselines/*.json'`) and averages the runs it matches, which is the cheap defence against a single unlucky baseline making every later run look like a regression. (#191)

- **Official GitHub Action** (`uses: kurok/pywrkr@v1`): runs a benchmark, gates the job on absolute thresholds and/or baseline regressions, writes the table to the job summary, and posts it on the PR — editing its own previous comment rather than appending a new one, so a branch with twenty pushes has one report instead of twenty. Exposes `passed`, `verdict`, `p50`/`p95`/`p99`, `rps`, `error-rate` and `total-requests` as step outputs; a metric the run did not produce comes back as an empty string so a consumer can tell "no data" from "zero". The action declares no `uses:` of its own — it installs pywrkr into a private venv with the runner's Python — so adopting it pulls nothing else into your supply chain, and every input reaches the shell through the environment rather than being interpolated into a script. (#192)
- **`pywrkr summary <results.json>`**: renders the markdown report, re-checks `--threshold` expressions and `--baseline`/`--fail-on` rules against an already-written results file, and appends action outputs to `--github-output`. Exit codes match the main command (`0` clean, `2` threshold breached, `3` regression, `1` usage). This is what the action calls, so the reporting logic is unit-tested Python rather than inline workflow bash. (#192)
- A threshold whose metric is absent from the results now **fails** rather than passing, on the results-file path used by CI. (#192; the live `reporting.evaluate_thresholds` path was fixed the same way in #213, so the two now agree.)

- **Streaming metrics export** (`--export-interval SECONDS`): OTel/Prometheus snapshots are pushed *during* the run instead of only at the end, so a 30-minute soak, an autofind ramp or a traffic-profile run is visible live — and a run killed part-way still leaves its last state in the TSDB rather than nothing at all. Counters stay cumulative so `rate()` works, while percentiles are computed over the last interval only: a spike 25 minutes ago must not still be dragging the current p95 around. Snapshots carry `export="interval"` / `export="final"` so a dashboard can tell live points from the closing state. Without the flag, behaviour is unchanged: one export at the end. (#193)
- A slow or unreachable collector cannot slow the run: sampling and sending are separate tasks joined by a bounded queue, and snapshots that are dropped, that fail, or that never complete are counted and reported at the end rather than passing as success. Measured cost against an unreachable collector was ~1% of throughput. `--export-interval` without an export endpoint, or below the 1s floor, is a startup error. (#193)

- **Public Python API**: `pywrkr.run()` / `pywrkr.arun()` return a typed `Result` instead of driving the CLI. Being pure Python is pywrkr's one structural advantage over k6/wrk/Gatling, and this is what cashes it in — load tests can live inside a pytest suite, a notebook, or an orchestration script. `Result.to_dict()` is byte-for-byte the `--json` structure (both come from the same builder), so a result feeds `pywrkr compare`, a dashboard, or a golden file with no translation. `Config` is the same object the CLI builds, so anything the CLI can express the library can too. Ships a `py.typed` marker. (#194)
- Library mode has no side effects: nothing printed, no signal handlers installed, and a breached threshold comes back as a `ThresholdVerdict` on the result (with `passed` / `exit_code`) rather than an `exit()`. `arun()` is safe to await inside an existing event loop; `run()` raises a clear error if called from one. An `on_tick` callback delivers `LiveStats` about once a second, and an exception from it is logged rather than taking the run down. (#194)

- **pytest plugin** (`pip install pywrkr[pytest]`): performance SLOs as ordinary tests in the suite that already exists, failing a PR the way a unit test does. `@pytest.mark.pywrkr(url=..., thresholds=["p95 < 200ms"])` plus the `pywrkr_result` fixture gives declarative SLOs — a breach fails the test naming the metric, the bound and what was measured — while `pywrkr_bench(url, **options)` runs a benchmark inline and returns the same `Result` as `pywrkr.run()`, accepting any `Config` field. `pywrkr_base_url`/`pywrkr_duration`/`pywrkr_connections` ini settings supply defaults; an absolute URL in a test always wins over the base URL. A summary table of every benchmark that ran is printed at the end. (#195)
- Benchmarks **skip unless `--pywrkr-run`** is passed. They put real load on whatever the base URL points at, and a test suite is run casually and often; the skip reason says how to opt in. `--pywrkr-json DIR` writes one schema-valid result per test, named after its node id, which is what `pywrkr compare` reads. (#195)
- `--pywrkr-run` combined with pytest-xdist is a **usage error, not a missing feature**: benchmarks running in parallel contend for the same CPU, sockets and target, so four workers each opening 50 connections put 200 on the host while each reports 50. Every number produced would be wrong in a way nothing downstream could detect, so the plugin refuses and says how to split the runs. xdist without `--pywrkr-run` is unaffected. (#195)
- The plugin ships as a top-level `pytest_pywrkr` module rather than `pywrkr.pytest_plugin`. pytest imports every registered plugin at startup, and any module under `pywrkr.` would pull in the package `__init__` and its whole public API — about 90ms added to every pytest run of any project that merely depends on pywrkr and never benchmarks anything. Nothing but pytest is imported at module scope; the benchmark runner is imported inside the fixture that needs it. (#195)

- **`pywrkr openapi-import`**: generate a scenario from an OpenAPI 3.0/3.1 document (JSON or YAML, local path or http(s) URL — including a running app's own `/openapi.json`). The API-first twin of `har-import`, with the same flag vocabulary: `--include`/`--exclude`/`--method`/`--tag`/`--base-url`/`--assert-status`/`-o`/`--format url-file`. Single-document `$ref` resolution, `securitySchemes` templated into auth headers, and no new dependencies — a bounded in-house reader rather than a validating spec library. (#196)
- The importer **does not invent data**, which is the whole design: a spec says an endpoint takes a `user_id` but rarely which ids exist, and guessing produces a scenario that benchmarks a 404 handler while looking like it worked. Values come from `example`, then `default`, then the first `enum`; a required parameter with none of those becomes a `${placeholder}` listed in an end-of-run report; an optional one is omitted rather than stubbed, because leaving it out is a request the spec allows while `?q=string` is a different request. Request bodies do get type stubs — the shape must match for the request to be accepted — with `format: uuid` rendered as `${uuid()}` so virtual users do not collide on a constant. Credentials are never invented. The report goes to stderr so `openapi-import spec.json > scenario.json` still yields valid JSON. (#196)
- Only GET and HEAD are generated unless methods are named explicitly: a scenario that DELETEs its way through an API because the spec documented the endpoint is not a helpful default. The number of operations skipped that way is reported rather than hidden. Swagger 2.0 is rejected with a pointer to a converter rather than half-translated, since its parameter model differs enough that a partial translation would silently drop request bodies. (#196)

- **Distributed runs stream to the master during the run.** A worker used to send exactly one message for the whole run, so a 30-minute distributed soak had no cluster-wide view until minute 30 — and a run killed at minute 25 left the master with nothing, though every worker had the numbers the whole time. Workers now send a periodic `progress` message and the master exports the merged cluster snapshot through the same `StreamingExporter` path a single-node run uses, tagged `role=master` with a `workers_reporting` count. Set up by `--export-interval` together with an OTel/Prometheus endpoint, exactly as on one node; `result` is untouched, so the end-of-run path is unchanged. (#215)
- Progress is requested through a key in the existing `config` message, absent when the master has nowhere to put the data — which is also exactly what an older master looks like, so a worker's silence is correct in both directions and no version handshake was needed. A plain distributed run puts no new traffic on the wire. (#215)
- Cluster counters are the sum of each worker's *latest* report, not of every report received, so they stay monotonic however the workers' intervals interleave — `rate()` on a counter that goes backwards reports negative throughput. Percentiles are computed from the workers' pooled raw samples rather than by averaging their percentiles, which is not a thing that can be averaged; samples are capped per interval by even stride so throughput cannot turn one window into an unbounded payload. A worker that stops reporting keeps its requests in the cumulative totals — they happened — but drops out of the current window and is named in a warning, so a partitioned node cannot make the cluster look busier than it is. (#215)
- `StreamingExporter` accepts additional sinks, which is what let the distributed path reuse its sampling, bounded queue and drop accounting instead of growing a second copy. Sinks are called from an executor thread; the contract is documented on `add_sink`. (#215)

- **Per-step thresholds**: `--threshold "step:checkout p95 < 800ms"`. For a scenario the aggregate `p95` is a blend of every step, so a flow whose login is 1ms and whose payment call is 250ms passes an aggregate budget while the step that matters is five times over it — and adding fast steps *improves* the number. Every metric the aggregate form accepts works per step, evaluated against that step's own samples and errors. The step name runs from `step:` to the metric, so the default `METHOD /path` naming needs no quoting despite its spaces. (#216)
- A `step:` threshold naming a step the scenario does not define, or given without `--scenario` at all, is rejected **before any load is applied**, with different messages because they need different fixes; the unknown-name error lists the names that do exist. A step that exists but never ran reports `not measured` and fails, as does one whose name was folded into `[other steps]` by the distributed step-name cap — it cannot report on data it cannot see. (#216)

- **`--no-read-body`** releases the connection instead of reading the response body, for runs where nothing looks at it. Opt-in, and the README states why: measured, avoiding the allocation saves *nothing* (a control that waits for the body without building an object is slower than reading at every size), the apparent ~5% gain is the run no longer timing receipt of the response, and on a 1.2 MiB payload it is 15% *slower*. Anything that inspects the body — an `extract` rule, a body assertion, `--verify-length`, `-v 3` — reads it regardless, decided per step so a scenario can mix both kinds. `--http2` is unaffected, since httpx has already read the body by the time its send returns. (#217)
- With the flag on, `total_bytes` and `transfer_per_sec_bytes` count only what was read, and `--json` records `config.read_body` so a zero is never ambiguous. `pywrkr compare` warns when one run read bodies and the other did not, rather than reporting the transfer-rate collapse as a regression. (#217)

### Changed

- Autofind never carried the observability settings into its per-step runs, so `pywrkr --autofind --otel-endpoint ...` exported nothing at all. Steps now inherit the endpoints, tags and export interval, and each carries a `step_users` label so the ramp is separable in a dashboard. (#193)

- `pywrkr.__all__` is now the documented public surface and is what the semantic-versioning promise covers. Worker internals that had leaked into the package namespace (`pywrkr.worker`, `pywrkr.user_worker`, `pywrkr.scenario_worker`, `pywrkr.show_progress`, `pywrkr.create_trace_config`, `pywrkr.make_url`, `pywrkr.LiveDashboard`) still import for one minor release but emit a `DeprecationWarning` pointing at `pywrkr.workers`. (#194)

- `pywrkr.ThresholdVerdict.actual` is now `float | None`; `None` means the metric could not be measured, and a new `measured` property says so directly. The only case that can be `None` is the case that previously reported a number that was not true, so any consumer formatting it was already being misled — but it is a public type widening. (#213)

### Fixed

- `run_benchmark` ignored the internal quiet flag, so distributed workers and any other sub-run printed a full benchmark report of their own partial results. It now honors it like `run_user_simulation` always did. (#194)

- **A threshold on a metric the run never produced no longer passes.** `reporting.evaluate_thresholds` substituted `0.0` for anything it could not measure, so `p95 < 500ms` — the common shape of a CI gate — reported **PASS** on a run that recorded no latency at all. A WebSocket run whose handshakes were all refused, or any run that completed no requests, went green. `_get_metric_value` now returns `None` for an unmeasurable metric and the threshold fails; the table prints `not measured` instead of a fabricated `0.00us`. A genuine zero is untouched: a run with requests and no errors still has `error_rate == 0.0` and still passes `error_rate < 1%`. (#213)
- `pywrkr compare`'s `error_rate` had the same defect from the other direction: `0` errors over `0` requests read as `0.0%`, so `--fail-on`/`--threshold` against a results file from an empty run also passed. A rate over no requests is now `None`. This means `reporting.evaluate_thresholds` and `pywrkr.ci.evaluate_from_results` finally agree on every metric for the unmeasured case, with a test that fails if they diverge again. (#213)
- Autofind's `--max-p95` gate carried the same substitution: a step that produced no responses had `p95 == 0.0`, sailed under any limit, and was declared sustainable — so the ramp kept climbing on a load level that never answered. A step now fails unless it actually measured something. `StepResult` gains `measured` and `latency_samples`, both also written to the autofind JSON so the p50/p95/p99 there can be told apart from placeholders. (#213)

- `pywrkr compare` no longer reports a config difference for a field absent from either results file. An unrecorded value cannot differ from anything, and without this every field added to the config snapshot would make older baselines warn about themselves. (#217)

- Resolve all 33 open CodeQL code-scanning alerts. Eleven `py/cyclic-import` findings are fixed by relocating tracing, WebSocket-reporting and signal-handler logic to the modules that actually own it, turning the import graph into a DAG (old import paths keep working via the existing deprecated-attribute shims); the remaining 22 (ineffectual statements, unused imports, mixed `import`/`from import` styles, unused test locals, an unclosed file, imprecise assertions) are fixed in place. (#222)
- Two findings surfaced only once the `actions` language started scanning `.github/workflows/` (below): `codecov/codecov-action` and `softprops/action-gh-release` were pinned to a floating version tag rather than a commit, and `# lgtm[...]` suppression comments — left over from LGTM.com-era scanning — are not honored by GitHub's current CodeQL Action, so four alerts marked intentional were still open. Both are fixed alongside a stray `test_streaming.py` import the first CodeQL pass missed. (#224)
- Add the `actions` language to the CodeQL workflow's matrix. Default setup had covered `.github/workflows/` before this repo's Python-only advanced-setup workflow took over, and a repo cannot run both for the same language — so workflow YAML had gone unscanned since. (#223)
- Relock `anyio` to 4.15.1 and `typing-extensions` to 4.16.0. CI installs the `httpx` extra unpinned, which pulled in a newer `anyio` whose `sentinel` import needs a `typing-extensions` newer than the one locked for `aiohttp`, crashing every HTTP/2 worker with an import error. (#225)

### Security

- Bump `aiohttp` to 3.14.3 and `h2` to 4.4.1, resolving four Dependabot alerts: an out-of-bounds heap read in aiohttp's C HTTP response parser (high), HTTP request smuggling via WebSocket upgrade, a WebSocket client accepting compressed frames without a negotiated `permessage-deflate`, and an h2 duplicate-`Host`-header smuggling vector (all medium). Both stay within existing `pyproject.toml` constraints, so only `uv.lock` changed. (#221)
- Pin `codecov/codecov-action` and `softprops/action-gh-release` in CI workflows to the commit each version tag currently points to, closing the window where a compromised or force-pushed tag would run in CI with this repo's secrets. (#224)
- Floor `pip` at 26.2.0 in `uv.lock` for GHSA-qwm4-qh6w-59xr / CVE-2026-13346 (mishandling of doubly-encoded package URLs from indexes). `pip` is reached only transitively, via `pip-audit` in the `security` extra; a `uv` constraint now blocks a future relock from resolving below the fix. (#225)

## [1.5.5] - 2026-07-29

### Security

- Bump `aiohttp` to 3.14.1 and `msgpack` to 1.2.1. (#182)
- Bump `pip` to 26.1.2 in `uv.lock` to resolve CVE-2026-8643 (path traversal in entry point names). (#198)

### Changed

- **Docker**: move the base image to `python:3.15-rc-alpine`. (#183)

### Fixed

- **Docker**: install the build toolchain needed for Alpine wheel compilation. (#184)

## [1.5.4] - 2026-06-15

### Added

- JSON output now includes an `rps_timeline` field (`[seconds_from_start, requests_in_interval]` pairs), so `--json` and programmatic consumers can access the throughput timeline. (#173)
- `run_master` accepts an optional `ready: asyncio.Event` that is set once the listener is bound, letting callers connect only after the bind completes. (#179)

### Fixed

- **Throughput timeline (single-node)**: the console printed only a header and HTML x-axis labels were large negative numbers, because the reporters subtracted the monotonic start time from an already-rebased timeline. Bucketing is now relative to the timeline's own origin. (#172)
- **Thresholds**: a unitless `--threshold` latency expression (e.g. `p99<5`) was silently interpreted as seconds; it now emits a warning naming the assumed unit so a misremembered unit no longer produces a falsely green CI gate. (#174)
- **Tests**: removed a connection race in the distributed worker-authentication tests that intermittently failed CI with `ConnectionRefusedError`. (#178, #179)

## [1.5.3] - 2026-06-12

### Fixed

- Update tests to use canonical imports after the CodeQL cleanup, and fix a `ruff` I001 import-sort error in tests.

### Changed

- Switch the README version badge to GitHub Releases.

## [1.5.2] - 2026-06-12

### Fixed

- Resolve all 10 remaining CodeQL code-scanning alerts.

## [1.5.1] - 2026-06-12

- Maintenance re-release (version bump only; no functional changes).

## [1.5.0] - 2026-06-12

### Added

- **Distributed auth**: HMAC-SHA256 challenge-response authentication for the master/worker protocol. (#165)

### Changed

- **Breaking for `from pywrkr import *` consumers**: removed 15 underscore-prefixed internal names from `__all__` (`_get_metric_value`, `_compare`, `_html_escape`, `_format_latency_short`, `_build_request_headers`, `_create_ssl_context`, `_step_passed`, `_extract_step_result`, `_write_autofind_json`, `_serialize_config`, `_deserialize_config`, `_serialize_stats`, `_deserialize_stats`, `_send_msg`, `_recv_msg`). They were never intended as public API and remain importable from their source modules (`pywrkr.reporting`, `pywrkr.workers`, `pywrkr.distributed`). (#159)
- Derive `__version__` from `importlib.metadata` to remove the dual-location version. (#149)
- Consolidate stats merging into `config.merge_stats` and apply the step-name cap in distributed mode. (#147)
- Unify the percentile formula via `_nearest_rank_idx`. (#118, #142)
- Split `print_results` into separate console-output and file-I/O halves. (#153)

### Security

- Escape dynamic HTML content in the report generators to prevent XSS. (#162)
- Eliminate shell injection in the ECS task and Jenkinsfile. (#163)
- Add SSRF protection to the Jenkins pipeline `TARGET_URL` parameter. (#161)
- Scope AWS credentials to `withCredentials` blocks in the Jenkinsfile. (#157)
- Warn when credentials are used with SSL verification disabled. (#160)

### Fixed

- Allow a list body in `ScenarioStep`. (#119, #141)
- Surface OTel/Prometheus export errors as a non-zero exit code. (#117, #143)
- Initialize `end_time` before the `try` block in `_finalize_run`.
- Create a fresh `trace_ctx` per scenario step.
- Remove the dead `WorkerStats.results` field.

### Performance

- Batch `rps_timeline` by second instead of per-request in the user and scenario workers. (#146)
- Move the LiveDashboard latency sort off the asyncio event loop. (#152)
- Hoist `ClientTimeout` construction outside the request loop for fixed-count runs. (#144)

### Dependencies

- Pin `aiohttp` to `~=3.14` to block future 4.x breakage. (#145)

### CI

- Enforce Codecov thresholds and add a runtime `__version__` check to the release workflow. (#156)
- Add an `all-checks-pass` gate and SHA-pin mutable action refs. (#155)
- Add a `test-otel` job so the OTel integration tests run in CI. (#151)

### Docs

- Lead the README with an animated demo, install, and a minimal example. (#106)
- Document `--ssl-verify` / `--ca-bundle` in the README options table; add pre-commit install to CONTRIBUTING. (#148)
- Warn about ReDoS risk on `--include` / `--exclude` regex patterns. (#164)

## [1.4.5] - 2026-06-06

### Security

- Bump `aiohttp` to `>=3.14.0` to fix CVE-2025-47279 and CVE-2025-47280. (#105)

## [1.4.4] - 2026-05-29

### Fixed

- Resolve audit-confirmed defects across all modules. (#102)

## [1.4.3] - 2026-05-25

### Security

- Bump `idna` 3.13 → 3.16 (CVE-2026-45409). (#100)

## [1.4.2] - 2026-05-18

### Security

- Upgrade `urllib3` to 2.7.0 to fix CVE-2025-4793 and CVE-2025-4435. (#98)

## [1.4.1] - 2026-05-02

### Fixed
- **HAR import**: precompile include/exclude regexes once and bound URL length passed to the matcher to 8192 characters. A pathological pattern such as `^(a+)+$` against a long URL could previously force `re.search` into catastrophic backtracking and freeze the importer; the cap converts that worst case into a fixed, small constant. Invalid regexes now also surface as a clear `ValueError` at filter setup rather than buried in the per-URL loop. (#96)

## [1.4.0] - 2026-05-02

### Fixed
- **Distributed mode** (`--master` / `--worker`): cap incoming message size at 256 MiB to prevent a peer from announcing a 4 GiB payload and forcing the receiver to allocate before any JSON parser runs. The worker also now applies a 300 s timeout to its initial config-receive call so a stalled or disconnected master no longer leaves the worker blocked indefinitely. (#90)
- **HTML report**: when every recorded latency is the same value (a fast in-process server, a single-request smoke run, or a sub-resolution benchmark), the response-time histogram now renders as a single green bar at the actual value instead of stretching across an arbitrary one-second range with all bars painted red. (#91)
- **CLI validation**: reject `--timeout <= 0`, `--ramp-up < 0`, `--think-time < 0`, `--think-jitter` outside `[0, 1]`, and `--rate-ramp <= 0` with a clean usage error rather than letting nonsense values propagate into the worker. (#92)
- **Scenario files**: `load_scenario` now reads YAML/JSON with `encoding="utf-8"` so non-ASCII step names or paths behave identically across platforms (Windows previously decoded with the platform default codec). (#92)
- **HAR import**: per the HAR spec, `postData.encoding == "base64"` indicates `text` is a base64-encoded payload (the form Chrome uses for non-text uploads). The importer was treating the base64 string itself as the request body, so generated scenarios replayed the base64 text rather than the bytes the browser actually sent. The base64 is now decoded; bodies that decode to non-UTF-8 bytes are dropped with a warning rather than silently sending the wrong payload. (#93)
- **Worker stats**: the request-error branch in `_make_request` appended directly to `stats.step_latencies[step_name]`, bypassing the `_MAX_STEP_NAMES` cap that the success path honours. A long benchmark with many distinct error step names could grow the dict without bound. The error branch now goes through `_record_step_latency`. (#94)

## [1.3.7] - 2026-04-27

### Fixed
- Resolve CodeQL `py/import-and-import-from` alerts in tests by switching to local imports. (#85, #86, #87)

### CI
- Migrate dependency management from pip/pip-compile to uv; replace `requirements-dev.txt` with `uv.lock`. (#88)

## [1.3.6] - 2026-04-17

### Fixed
- Resolve remaining CodeQL code scanning alerts (unused/repeated imports, ineffectual statements)

## [1.3.5] - 2026-04-17

### Fixed

- Resolve CodeQL code-scanning alerts. (#79)

### Security

- Bump `aiohttp` and `pytest` to resolve Dependabot security alerts. (#77)

### CI

- Add CodeQL analysis, update `actions/checkout` to v6, and add a CodeQL badge. (#78)

## [1.3.4] - 2026-04-01

### Fixed

- Replace all `python pywrkr.py` invocations with `pywrkr` in README (48 occurrences)
- Update README usage block to match actual `--help` output (was missing 15+ flags)
- Update README Requirements to `pip install pywrkr` instead of `pip install aiohttp`
- Fix test count in CONTRIBUTING.md from ~300 to ~700
- Update SECURITY.md supported versions to 1.3.x

### Removed

- Remove unused `black` from lint dependencies and `[tool.black]` config section
- Regenerate requirements-dev.txt without black and its transitive dependencies

## [1.3.3] - 2026-03-31

### Changed

- Add GOVERNANCE.md with BDFL governance model and path to maintainership
- Add response time expectations (7-day SLA) to CONTRIBUTING.md
- Update PyPI development status classifier from Beta to Production/Stable
- Add README badges (CI, PyPI, Python versions, license, coverage)
- Add Contributing section to README linking to CONTRIBUTING.md and CODE_OF_CONDUCT.md
- Add CHANGELOG.md covering all releases from v0.9.2 to present
- Add dependabot.yml for automated pip and GitHub Actions updates
- Add CODEOWNERS for automatic review assignment
- Add FUNDING.yml for GitHub Sponsors
- Fix PR template linter reference from flake8 to ruff
- Fix GitHub ruleset status check name mismatch
- Fix CONTRIBUTING.md Questions link to point to GitHub Discussions

## [1.3.2] - 2026-03-31

### Security

- Bump Pygments 2.19.2 to 2.20.0 to fix ReDoS vulnerability (CVE-2026-4539)

## [1.3.1] - 2026-03-30

### Fixed

- Bump requests 2.32.5 to 2.33.0
- Use total elapsed time in rate limiter test to avoid CI flakiness

### Changed

- Increase test coverage from 92% to 95%

## [1.3.0] - 2026-03-20

### Added

- Multi-region distributed load testing on AWS ECS/Fargate infrastructure
- CLAUDE.md with repo rules and PR workflow directives
- Sanitize-pr-description workflow
- Coverage tests for main.py validation helpers

### Fixed

- Suppress aiohttp DeprecationWarning on Python 3.12+
- Make rate limiter tests resilient to CI timing jitter
- Relax flaky rate limiter test threshold for macOS CI
- Remove corrupted `.github` tree entry
- Regenerate stale HAR import example files
- Pass CODECOV_TOKEN secret to codecov-action v5
- Upgrade test-results-action from v1 to v5
- Add explicit permissions to sanitize-pr-description workflow

### Changed

- Comprehensive CI pipeline enhancements (lint, pre-commit, test matrix, typecheck, security)

## [1.2.3] - 2026-03-16

### Fixed

- Fix spurious `ClientConnectionError` in request-count mode — shared `TCPConnector` was being closed prematurely by setting `connector_owner=False`
- Add input validation for `--connections`, `--threads`, `--duration`, `--num-requests` CLI parameters
- Fix unhandled tracebacks for `--scenario` file errors with clean argparse messages

### Added

- `base_url` support in scenario files — `--scenario` no longer requires a positional URL argument

## [1.2.2] - 2026-03-16

### Fixed

- Allow `--scenario` without positional url argument

## [1.2.1] - 2026-03-16

### Fixed

- Resolve `RuntimeWarning` when running `python -m pywrkr` by adding `__main__.py` entry point
- Use `None` sentinel for file params to support stdout patching in tests

### Changed

- Refactor traffic_profiles.py — improve validation and parsing
- Refactor workers.py — improve quality, safety, and observability
- Refactor reporting.py — extract chart color constants, add TextIO type hints, consolidate export metrics, extract Gatling HTML report to `string.Template`

## [1.2.0] - 2026-03-12

### Fixed

- Shared connection pool — all worker groups now share a single `TCPConnector`
- Parameter validation — reject invalid CLI arguments with clear error messages
- Rate limiter lock contention — remove unnecessary `asyncio.Lock`
- Error handling and resource cleanup with `try/finally` for `connector.close()`

### Changed

- Memory-bounded sampling — replace unbounded lists with `ReservoirSampler` (Algorithm R)
- Simplify complex functions — extract shared runner lifecycle helpers
- Type safety — replace bare `dict` parameters with typed `ActiveUsers` and `RequestCounter`
- Deduplicate workers — extract `_build_request_headers` and `_merge_all_stats`

### Added

- 81 new tests covering reporting, multi-URL, distributed, and worker utilities
- Field-completeness guard for distributed config serialization
- `ruff format` check in CI workflow

## [1.1.1] - 2026-03-11

### Changed

- Replace all `print()` with structured logging via Python `logging` module
- Narrow `except Exception` to specific exceptions
- Extract helper functions to reduce duplication
- Add docstrings to all major async functions

### Added

- `SSLConfig` dataclass with env var support (`PYWRKR_SSL_VERIFY`, `PYWRKR_CA_BUNDLE`)
- `--ssl-verify` and `--ca-bundle` CLI flags
- `mypy`, `black`, `ruff` configurations in `pyproject.toml`
- 42 new tests covering SSL config, helpers, timeouts, cancellation, and edge cases

## [1.1.0] - 2026-03-11

### Added

- Distributed load testing infrastructure on AWS ECS Fargate with Jenkins orchestration
- Terraform modules — VPC networking, IAM roles, ECR registry, ECS cluster, CloudWatch logging
- Jenkins 10-stage declarative pipeline with parameterized builds
- AWS Cloud Map service discovery for worker-master communication
- Interactive HTML report generator (`generate_report.py`) with Chart.js visualizations
- Comprehensive deployment documentation with architecture diagrams

### Fixed

- Distributed mode correctly passes `html_report` config to the report builder
- Test suite version check no longer hardcodes a specific version string

## [1.0.5] - 2026-03-11

### Added

- HAR / browser-recording import (`pywrkr har-import`) — convert HAR files to pywrkr scenarios or URL lists
- Domain filtering, regex include/exclude patterns, think time derivation
- Two output formats: `scenario` (JSON) and `url-file`
- 41 new tests for HAR parsing, filtering, conversion, and CLI
- Sample HAR file and generated outputs in `examples/`

## [1.0.4] - 2026-03-11

### Fixed

- Fix PyPI publish failure — `pyproject.toml` version now matches release tag

### Changed

- Remove deprecated `@unittest_run_loop` decorator (aiohttp 3.8+)
- Upgrade GitHub Actions to Node.js 24-compatible versions
- Split `_build_parser` into 6 focused helper functions
- PEP 8 import ordering across all modules

## [1.0.3] - 2026-03-11

### Changed

- Decompose 250+ line `main()` into focused functions
- Reduce import complexity — removed 93 lines of re-exports
- Add docstrings, PEP 604 type annotations, extract 12 default constants
- Add community standards: Code of Conduct, contributing guide, security policy, issue/PR templates

### Added

- 11 new tests (parser helpers, default constants validation)
- CodeQL workflow for security analysis
- Examples folder with sample benchmark outputs

## [1.0.2] - 2026-03-11

### Security

- Add explicit `permissions: contents: read` to CI workflow for least-privilege access

## [1.0.1] - 2026-03-11

### Added

- Traffic profiles — realistic traffic shaping (`--traffic-profile`) with 6 built-in shapes: sine, step, sawtooth, square, spike, business-hours
- CSV replay for production traffic curves
- 27 new unit tests for traffic profiles

### Fixed

- Fix f-string backslash syntax for Python 3.10/3.11 compatibility (PEP 701)
- Fix flaky threshold test with floating-point boundary comparison

## [0.9.5] - 2026-03-11

### Added

- Gatling-style interactive HTML reports (`--html-report`)
- Response time distribution histogram, percentile curve, throughput timeline, status code breakdown
- Dark theme, responsive layout, offline-capable
- 20 new tests for HTML reports

## [0.9.2] - 2026-03-11

### Added

- Initial public release
- Five benchmarking modes: duration, request-count, user simulation, rate limiting, auto-ramping
- Detailed latency statistics with percentiles (p50-p99.99) and histogram
- Latency breakdown: DNS, TCP connect, TLS, TTFB, transfer
- SLO-aware thresholds with CI-friendly exit codes
- Rate limiting and rate ramping
- Scripted scenarios (YAML/JSON)
- Live TUI dashboard (optional, via Rich)
- Multi-URL testing from file
- Distributed master/worker mode
- Observability export: OpenTelemetry and Prometheus
- Output formats: terminal, JSON, CSV, HTML

[1.3.4]: https://github.com/kurok/pywrkr/compare/v1.3.3...v1.3.4
[1.3.3]: https://github.com/kurok/pywrkr/compare/v1.3.2...v1.3.3
[1.3.2]: https://github.com/kurok/pywrkr/compare/v1.3.1...v1.3.2
[1.3.1]: https://github.com/kurok/pywrkr/compare/v1.3.0...v1.3.1
[1.3.0]: https://github.com/kurok/pywrkr/compare/v1.2.3...v1.3.0
[1.2.3]: https://github.com/kurok/pywrkr/compare/v1.2.2...v1.2.3
[1.2.2]: https://github.com/kurok/pywrkr/compare/v1.2.1...v1.2.2
[1.2.1]: https://github.com/kurok/pywrkr/compare/v1.2.0...v1.2.1
[1.2.0]: https://github.com/kurok/pywrkr/compare/v1.1.1...v1.2.0
[1.1.1]: https://github.com/kurok/pywrkr/compare/v1.1.0...v1.1.1
[1.1.0]: https://github.com/kurok/pywrkr/compare/v1.0.5...v1.1.0
[1.0.5]: https://github.com/kurok/pywrkr/compare/v1.0.4...v1.0.5
[1.0.4]: https://github.com/kurok/pywrkr/compare/v1.0.3...v1.0.4
[1.0.3]: https://github.com/kurok/pywrkr/compare/v1.0.2...v1.0.3
[1.0.2]: https://github.com/kurok/pywrkr/compare/v1.0.1...v1.0.2
[1.0.1]: https://github.com/kurok/pywrkr/compare/v0.9.5...v1.0.1
[0.9.5]: https://github.com/kurok/pywrkr/compare/v0.9.2...v0.9.5
[0.9.2]: https://github.com/kurok/pywrkr/releases/tag/v0.9.2
