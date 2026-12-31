# Architecture

This page is for people who change pywrkr. It shows what each module does and how a run moves
through them.

## Front ends

| Entry point | Module | Notes |
|-------------|--------|-------|
| `pywrkr` and `python -m pywrkr` | `main.py` | Parses and validates the command line, then picks a runner |
| `pywrkr.run()` and `pywrkr.arun()` | `api.py` | Build the same `Config`, return a typed `Result`, print nothing |
| pytest plugin | `pytest_pywrkr.py` | Calls `pywrkr.run()` |
| GitHub Action | `action.yml`, `action/` | Runs the CLI, then `pywrkr summary` |

The CLI and the library share one configuration object (`BenchmarkConfig` in `config.py`, exported
as `pywrkr.Config`) and one results dictionary (`build_results_dict` in `reporting.py`). For this
reason `Result.to_dict()` has the same keys as a `--json` file.

`main()` checks for the subcommands `har-import`, `openapi-import`, `compare` and `summary` before
it builds the main parser. The main parser has a positional URL that would otherwise take the
subcommand name.

## Modules

All paths are under `src/pywrkr/`.

**Configuration and shared types**

| Module | Purpose |
|--------|---------|
| `config.py` | Defaults, configuration and statistics classes, URL checks and redaction, scenario loading, signal handling (`Interrupt`) |
| `exit_codes.py` | Exit codes and the one rule that combines them |
| `status_keys.py` | Turns status codes chosen by the server into a limited set of keys |
| `terminal.py`, `markdown.py` | Escape text from outside pywrkr before it is printed or put in a report |

**Load generation**

| Module | Purpose |
|--------|---------|
| `workers.py` | Request workers, virtual users, scenario workers, the runners, autofind, live dashboard |
| `traffic_profiles.py` | Rate limiter and traffic profiles |
| `websockets.py` | WebSocket runner and scenario `ws:` steps |
| `multi_url.py`, `multi_types.py` | `--url-file` runs |
| `distributed.py` | Master and worker, their wire protocol and the merge of results |

**HTTP clients**

| Module | Purpose |
|--------|---------|
| `backends.py` | One interface over aiohttp (HTTP/1.1) and httpx (HTTP/2), TLS checks, latency tracing |
| `h2_pool.py` | Connection pool for `--http2` that opens another connection when one has no free stream |
| `redirects.py` | Removes custom headers when a redirect leaves the first origin |
| `netguard.py` | Refuses private addresses when `PYWRKR_DENY_PRIVATE_TARGETS` is set |

**Scenarios**

| Module | Purpose |
|--------|---------|
| `templating.py` | `${...}` substitution, template functions, extraction rules |
| `assertions.py` | Step assertions |
| `feeders.py` | CSV and JSON data sets |
| `user_regex.py` | Bounded matching of user regexes against response text |
| `har_import.py`, `openapi_import.py` | Generate scenarios and URL files |

**Results**

| Module | Purpose |
|--------|---------|
| `reporting.py` | Terminal, JSON, CSV and HTML output, thresholds, final metrics export |
| `formatting.py` | How byte counts and durations are written in the reports |
| `svg_charts.py`, `templates/` | Charts and page template of the HTML report |
| `streaming.py` | Metrics export during the run |
| `compare.py`, `multi_baseline.py` | Baseline comparison, for one run and per endpoint |
| `ci.py` | Markdown summary, outputs and pull request comment for CI |

## How a run works

1. `main.py` validates everything it can before it sends a request. A mistake in the command line,
   or in a file that it names, exits `64`.
2. `_run_mode` picks a runner:

   | Condition | Runner |
   |-----------|--------|
   | `ws://` or `wss://` target | `run_websocket_benchmark` |
   | `--url-file` | `run_multi_url`, which runs the endpoints one after another |
   | `--master` | `run_master` |
   | `--autofind` | `run_autofind`, which calls the user simulation once per step |
   | `-u` | `run_user_simulation` |
   | Anything else | `run_benchmark` |

3. The runner creates one asyncio task per connection or virtual user. Each task writes to its own
   `WorkerStats`, so tasks need no locks. The tasks share one HTTP backend and, when `--rate` is
   set, one `RateLimiter`.
4. The run ends at its deadline, at its request count or on a signal. After a stop request, workers
   get a grace period of at most 2 seconds. Requests still in flight after that are cancelled and
   are not counted as errors.
5. `_finalize_run` merges the statistics and then works in a fixed order: metrics export,
   thresholds, report and files, baseline gate, exit code. The export comes first so that the
   report and the JSON file can record a failed export.
6. `combine_exit_codes` picks one exit code from all the verdicts.

Latency values are kept in a `ReservoirSampler`, a uniform random sample of up to 100,000 values
for each connection or user, and of up to 10,000 values for each scenario step. The merged result
has up to 100,000 values for the run. Its steps share 80,000 values, with at least 10,000 for each
step. The size of a result therefore does not depend on the number of requests.

A sample is good for percentiles only. `LatencySampler` and `BreakdownSampler` also count each value
that they drop. Their `totals()` adds the values that they hold, and so covers every request: the
minimum, the maximum, the sums for the mean and the standard deviation, and the number of new
connections. `merge_reservoirs` weights each source by the requests it has seen and merges the
totals too. Reports read them through `LatencySummary`. Do not call `min()`, `max()` or `len()` on a
sampler for a report.

## Rules to keep

- **Text from outside is untrusted.** Server responses, file contents and step names pass through
  `terminal.py`, `markdown.py` or HTML escaping before output. URLs are redacted before they are
  logged or saved.
- **Sets of keys are bounded.** Error types, status codes, step names and content encodings have
  limits, because the server can choose their values.
- **The results schema only grows.** `schema_version` changes when a key is removed, renamed or
  changes meaning. See [Output](output.md).
- **`pywrkr.__all__` is the public API.** Other names can change in any release. See
  [Python API](python-api.md).
- **Optional dependencies are imported late.** The core needs only aiohttp. An option whose extra
  is missing fails before the run starts.
