# Using pywrkr in CI

This page is the reference for gating a build on a benchmark: thresholds, baselines, the
`compare` and `summary` subcommands, and the GitHub Action.

## Exit codes

| Code | Meaning for a gate |
|------|--------------------|
| `0` | Every gate passed |
| `1` | The run failed, a `--baseline` could not be read after the run, or `--strict-config` found a different load |
| `2` | A `--threshold` was breached |
| `3` | A `--fail-on` rule fired or could not be evaluated |
| `4` | Only the metrics export failed |
| `64` | Invalid command line or input file. No request is sent |
| `130` | The run was interrupted |

When several apply, `2` wins over `3`, then `1`, then `4`. See
[Exit codes](cli-reference.md#exit-codes) for the complete rules.

## Thresholds

A threshold is an absolute pass/fail condition on the current run. Repeat `--threshold` (short form
`--th`) for several.

```bash
pywrkr http://localhost:8080/ -c 100 -d 30 \
    --th "p95 < 300ms" \
    --th "p99 < 1us" \
    --th "error_rate < 1%" \
    --th "rps > 100"
```

The results are printed after the run. Any threshold failure gives exit code `2`. The `p99 < 1us`
rule is deliberately strict so the sample transcript shows a failing threshold; use a practical limit
such as `p99 < 1s` for a typical latency gate.

```text
  SLO Threshold Results (GET http://127.0.0.1:8734/):
  Expression                           Actual   Status
  ------------------------------ ------------   ------
  p95 < 300ms                          2.62ms     PASS
  p99 < 1us                            2.81ms     FAIL
  error_rate < 1%                       0.00%     PASS
  rps > 100                           4084.65     PASS

  Thresholds: SOME FAILED
```

The form is `<metric> <operator> <number>[unit]`. `--json` records each verdict under `thresholds`
(see [output.md](output.md)).

### Metrics

| Metric | Meaning |
|--------|---------|
| `p50`, `p75`, `p90`, `p95`, `p99` | Latency percentiles |
| `p99.9`, `p99.99` | Tail percentiles. Recorded only with at least 1,000 and 10,000 latency samples |
| `min_latency`, `max_latency`, `avg_latency`, `median_latency`, `stdev_latency` | Latency summary |
| `error_rate` | Errors as a percentage of requests |
| `rps` | Requests per second |
| `total_requests`, `total_errors` | Counts |
| `total_bytes` | Body bytes received, after decompression |
| `transfer_rate` | `total_bytes` per second |
| `duration` | Run time |

Aliases: `mean_latency` is `avg_latency`, `p50_latency` is `p50`, `requests_per_sec` is `rps`.
`--fail-on` and `summary --threshold` use the same names.

### Operators

`<`, `<=`, `>`, `>=` and `==`. `==` works only on `total_requests`, `total_errors`, `total_bytes`
and `error_rate`. It compares the exact value, so use it only for a rate that has a short decimal
form, such as `0%` or `28%` (7 errors in 25 requests). One error in 3 requests does not equal
`33.3333333333%`.

### Units

| Metric kind | Accepted units |
|-------------|----------------|
| Latency metrics and `duration` | `ms`, `s`, `us`. A bare number means seconds and logs a warning |
| `error_rate` | An optional `%` |
| `rps`, counts, `total_bytes`, `transfer_rate` | None. A bare number (bytes for the byte metrics) |

Reports show byte values as `KB`, `MB` and so on (1 KB is 1,024 bytes). The JSON files hold the exact
number.

A run can end a few milliseconds after `-d`, so `duration <= 2s` can fail on a `-d 2` run. Leave a
margin.

### Missing values fail

A threshold on a metric the run did not produce fails and prints `not measured`. This covers a run
with no latency samples and `p99.9` with too few samples. A measured zero is a real value, so
`error_rate < 1%` passes a run with requests and no errors.

### Per-step thresholds

In a [scenario](scenarios.md), the overall percentiles mix all steps. `step:<name>` scopes a
threshold to one step.

```bash
pywrkr http://localhost:8080 --scenario checkout.json -u 50 -d 60 \
    --th "step:login p95 < 200ms" \
    --th "step:payment error_rate < 0.5%" \
    --th "p95 < 1s"
```

- Step metrics: `p50`, `p75`, `p90`, `p95`, `p99`, `p99.9`, `p99.99`, `avg_latency`,
  `max_latency`, `min_latency`, `error_rate`, `rps`. Aliases are not accepted here.
- Operators: `<`, `<=`, `>`, `>=`. There is no `==`.
- The step name runs from `step:` to the metric, so it may contain spaces and colons.
- A `step:` threshold without `--scenario`, or naming a step the scenario does not define, exits
  `64` before any request.
- A step that never ran, for example because an earlier step aborted the iteration, fails as
  `not measured`.

`--autofind` rejects `--threshold`. Use `--max-p95` and `--max-error-rate` there (see
[load-modes.md](load-modes.md)).

## Baselines

A baseline gate compares the current run with an earlier one and fails on the change.

```bash
# Record a known-good run
pywrkr https://api.example.com/ -c 100 -d 30 --save-baseline baseline.json

# Compare a later run with it
pywrkr https://api.example.com/ -c 100 -d 30 --baseline baseline.json \
    --fail-on "p95 > +10%" --fail-on "rps < -5%"
```

| Option | Description |
|--------|-------------|
| `--baseline FILE_OR_GLOB` | Compare this run with earlier `--json` results |
| `--save-baseline FILE` | Write this run's results to `FILE`, in the `--json` format |
| `--fail-on RULE` | Fail with `3` when the change matches the rule. Repeatable. Needs `--baseline` |
| `--strict-config` | Fail with `1` when the two runs used a different load. Needs `--baseline` |
| `--compare-format` | `table` (default), `markdown` or `json` |

`--baseline` without `--fail-on` prints the comparison and never fails on it. pywrkr warns about
this. `--autofind` refuses `--baseline`, `--save-baseline` and `--fail-on`.

### `--fail-on` rules

A rule states when the gate fails. It compares the change from the baseline, never the raw value.

| Rule | Fails when |
|------|------------|
| `p95 > +10%` | p95 rose by more than 10% |
| `rps < -5%` | Throughput dropped by more than 5% |
| `p99 > +50ms` | p99 rose by more than 50 ms |
| `error_rate > +0.5` | The error rate rose by more than 0.5 percentage points |
| `step:checkout.mean > +20ms` | That step's mean latency rose by more than 20 ms |

- The operators are `>` and `<` only.
- A `%` makes the change relative to the baseline value. Without it the change is absolute, in the
  metric's own unit. Latency rules accept `ms`, `s` and `us`; a bare number means seconds.
- `error_rate > +10%` is 10% of the baseline error rate, not 10 percentage points.
- Metrics and aliases are the same as for thresholds.
- Step rules are written `step:<name>.<field>`. Fields: `count`, `errors`, `requests_per_sec`,
  `error_rate`, `min`, `max`, `mean`, `median`, `stdev`, `p50` to `p99.99`.
- A step name can hold any characters, as in `--threshold`, so the default names work:
  `step:Step 1: GET /a p95 > +10%`. A space can replace the `.` before the field. With a space, the
  `--threshold` names `avg_latency`, `min_latency`, `max_latency` and `rps` work too.

A rule that cannot be evaluated fails. If either run lacks the metric, the rule shows `[UNKNOWN]`
and the exit code is `3`. With a baseline value of 0, a relative rule treats 0 to 0 as `+0.00%`,
and 0 to anything else as infinite. `NaN` and `Infinity` count as missing.

```text
  [FAIL] p95 > +10%: +255.28% exceeded p95 > +10%
  [FAIL] rps < -5%: -72.44% exceeded rps < -5%
  [UNKNOWN] step:x.mean > +1ms: not evaluated: step:x.mean missing from the baseline run (steps in that run: none)

  REGRESSION: 2 of 3 rule(s) fired, 1 could not be evaluated
```

The full output starts with a table of every metric with `Baseline`, `Current`, `Delta` and
`Change` columns.

### Config differences

pywrkr warns when the runs differ in `mode`, `connections`, `users`, `pool_size`, `duration`,
`num_requests`, `rate`, `rate_ramp`, `traffic_profile`, `ramp_up`, `think_time`, `think_time_jitter`,
`message_interval`, `http2`, `url_host`, `read_body`, `max_response_bytes`, `keep_alive` or `timeout_sec`.
See [the `config` block](output.md#the-config-block) for their meaning. With `-u`, `connections` is the
number of users and `pool_size` is `-c`. A field that one file did not record is skipped.
`threads` is not compared, because `-t` does not change the load.
`--strict-config` turns the warning into exit `1`, even when a rule also fired.

What is requested is not compared: the path, method, headers, body and the steps of a scenario.

```text
  WARNING: config differs -- connections: baseline 10 vs current 3
```

### Missing or invalid baseline

- A file that exists but is not a usable results file exits `64` before any request. A pipe, such as
  `<(cmd)`, is read after the run, so an unusable one exits `1`.
- A missing file, or a glob that matches nothing, is reported after the run and exits `1`
  (`Baseline pattern matched no files: ...`). `--save-baseline` still writes, so a rolling job
  works from its second run.

### When the save is skipped

`--save-baseline` leaves the destination untouched and prints `Baseline not saved to FILE: <reason>`
on stderr in any of these cases.

- The run was interrupted.
- Every request failed (for WebSocket, no socket opened).
- A connection or virtual user crashed.
- The achieved rate fell below the `--fail-on-rate` floor.
- An output file such as `--json` could not be written.
- A distributed master got results from only some workers and `--allow-partial` is off.

Skipping the save leaves the exit code unchanged. A threshold breach, a baseline regression, an
export failure or an advisory rate shortfall alone still allows a save.

### Keeping a baseline up to date

`--baseline`, `--save-baseline` and `--json` must name three different files. The same file for two
of them, also through `./`, a symlink or a hard link, exits `64` before any request. The same goes
for a `--csv` or `--html-report` file that is also one of these three, or a file that a `--baseline`
glob matches. Devices such as `/dev/null` may repeat.

To refresh one file, save to a new file and move it into place only when the run exits `0` (all
gates passed). Delete the new file first, because a skipped save would leave an old one for `mv` to
promote. Create the first
`baseline.json` with a plain `--save-baseline baseline.json` run.

```bash
rm -f new.json
pywrkr https://api.example.com/ -c 100 -d 30 \
    --baseline baseline.json --fail-on "p95 > +10%" --save-baseline new.json \
    && mv new.json baseline.json
```

### Averaging several runs

A glob (`*`, `?`, `[`) averages every matching file, which reduces noise from one lucky or unlucky
run. Quote it. A path that exists as a file is read as a file, even with these characters. `**` does
not recurse.

```bash
pywrkr compare 'baselines/*.json' current.json --fail-on "p95 > +10%"
```

- The glob is read before the current run writes anything, so a run is never part of its own
  average.
- Each value is a mean of the per-run values, percentiles included.
- `error_rate` is pooled instead, for the run and for each step: total errors over total requests. A
  run with 1 failed request of 1 and a run with 0 of 99 give 1%, not 50%. Runs without a request do
  not change it.
- If any file reports `total_errors`, a legacy file with zero requests and no `total_errors`
  contributes zero to the mean error count and pooled run-level rate. If a file with requests
  omits `total_errors`, both metrics are unknown and their comparison rules fail as unevaluated.
- The `error_rate` of a step is unknown in the same way if a file of a run with errors does not say
  how many the step had.
- A step or percentile that only some files have is averaged over those files. The output notes
  steps with fewer runs.
- Files that disagree on a config field are reported, and fail under `--strict-config`.
- A `--url-file` or `--autofind` result in the glob is an error.

A common recipe is to run 3 to 5 times, discard the first run as warm-up and keep the rest.

## `pywrkr compare`

`compare` gates two existing results files without sending any request.

```bash
pywrkr compare baseline.json current.json --fail-on "p95 > +10%" --format markdown
```

| Argument | Description |
|----------|-------------|
| `baseline` | Results file or glob |
| `current` | Results file |
| `--fail-on RULE` | Regression rule. Repeatable |
| `--format` | `table` (default), `markdown` or `json` |
| `--strict-config` | Exit `1` when the load differs |

Exit codes: `0` no regression, `1` config mismatch with `--strict-config`, `3` a rule fired or could
not be evaluated, `64` a bad command line or a missing or invalid file. Note that `compare` and
`summary` exit `64` for a missing baseline, while a benchmark run exits `1`.

The `json` format has `schema_version`, `regressed`, `exit_code`, `baseline_sources`,
`baseline_runs`, `config_warnings`, `baseline_notes`, `metrics` and `rules`. Each metric has
`metric`, `unit`, `baseline`, `current`, `delta` and `delta_pct`. Each rule has `expression`,
`metric`, `regressed`, `status` (`pass`, `fail` or `unknown`) and `reason`.

Both `compare` and `summary` take single-run files. They refuse `--url-file` results (but `summary`
accepts one for thresholds) and `compare` refuses `--autofind` results.

## `pywrkr summary`

`summary` turns a `--json` file into a markdown report for a job summary or PR comment. It
re-checks thresholds against the file and can compare with a baseline.

```bash
pywrkr http://localhost:8080/ -c 50 -d 30 --json results.json
pywrkr summary results.json \
    --threshold "p95 < 500ms" \
    --baseline perf/baseline.json --fail-on "p95 > +10%" \
    --title "Checkout API" --target "staging" \
    --output report.md
```

| Option | Description |
|--------|-------------|
| `--threshold`, `--th` | Threshold to check against the file. Repeatable |
| `--baseline FILE_OR_GLOB` | Baseline to compare with |
| `--fail-on RULE` | Regression rule. Repeatable. Needs `--baseline` |
| `--title` | Report heading (default `pywrkr performance report`) |
| `--target` | Target label under the heading |
| `--marker` | Add the hidden comment marker the GitHub Action uses |
| `-o`, `--output FILE` | Write the markdown to a file. Its folder must exist |
| `--github-output FILE` | Append `key=value` lines, usually to `$GITHUB_OUTPUT` |

Trimmed output:

```markdown
## Checkout API

`staging` · `duration` · `10 connections` · `3s`

| Metric | Value |
| --- | ---: |
| Requests | 3,324 |
| Error rate | 0.00% |
| Latency p95 | 9.42ms |

### Thresholds

- ✅ `p95 < 500ms` — actual 9.42ms

...

**Failed:** performance regressed against the baseline.
```

Exit codes: `0` passed, `2` a threshold failed, `3` a rule fired or could not be evaluated, `4` the
results file records a failed metrics export and nothing else failed, `64` a bad command line or
input. A results file that pywrkr did not write in this form is bad input: a newer
`schema_version`, no `total_requests`, or a request, error or byte count that is negative or not a
whole number. `summary` writes no report and no outputs for it.

`summary` does not fail a file only because every request in it failed; check the exit code
of the benchmark run as well. It has no `--strict-config`; config differences appear as warnings.

`--github-output` writes `p50`, `p95`, `p99`, `rps`, `error_rate`, `total_requests` and `passed`.
`passed` reflects thresholds only, not the baseline rules. Latencies are in seconds. A value the
file does not have is empty.

For a `--url-file` result, thresholds are checked per endpoint and the report has one table of
endpoints and one of verdicts. `--baseline` and `--fail-on` are refused with `64`. The outputs are:

- `p50`, `p95`, `p99`: the highest value among the endpoints;
- `rps`: total requests over the summed endpoint durations;
- `error_rate`: total errors over total requests;
- `total_requests`: the sum;
- `passed`: `false` when any endpoint fails any threshold.

If an endpoint with requests omits `total_errors`, the `error_rate` output is empty and the
Markdown summary omits the aggregate Errors and Error rate rows. A legacy endpoint with zero
requests can omit `total_errors` and contribute zero when another endpoint records it. When every
endpoint omits `total_errors`, the aggregate error count and rate are unknown. Transfer totals and
rates require byte counts from every endpoint, including idle endpoints.

For an `--autofind` result, `--threshold`, `--baseline` and `--fail-on` are refused with `64`. The
exit code is `0` when a sustainable user count was found (or the ramp was interrupted) and `2` when
none was. The outputs also include `max_sustainable_users`. The latencies, `rps` and `error_rate`
are those of the step at that count, `total_requests` is the sum over the steps, and `passed` is
`true` only when a count was found. If no step failed, the report shows the count as `at least N`,
and the file has `limit_found: false`: the count then follows `--max-users`, not the target.
A file with a malformed step, or with a count that does not belong to a step that passed, is refused
with `64` and nothing is written.

## Baselines with --url-file

`--save-baseline` and `--baseline` work with `--url-file`. Each endpoint gets its own verdict.

```bash
pywrkr --url-file urls.txt -c 50 -d 30 --save-baseline baseline.json
pywrkr --url-file urls.txt -c 50 -d 30 --baseline baseline.json --fail-on "p95 > +10%"
```

The baseline is the run's `--json` document, so any `--url-file` results file works. The output has
one comparison block per endpoint and a closing line. If every request to any one endpoint fails, the batch baseline is skipped. A threshold-only failure
is different: the requests completed, but an endpoint breached a threshold; the batch may still save
a baseline. Promote a candidate baseline only when the command exits `0`.

```text
  NEW (no baseline, not gated): GET http://127.0.0.1:8734/slow
  REMOVED (in the baseline only): GET http://127.0.0.1:8734/search?q=<redacted>
  BASELINE: all 1 compared endpoint passed the gate; 2 NEW/REMOVED endpoint(s) not compared, not gated
```

With `--compare-format json` the result is one object with `endpoints` (each with its comparison),
`new_endpoints`, `removed_endpoints`, `not_run_endpoints`, `regressed` and `exit_code`.

### Matching

An endpoint is its method plus its redacted URL, for example `GET http://host/path?id=<redacted>`.
Reordering the URL file changes nothing, and a rotated query value still matches. Userinfo, query
values, `;params` and fragments never reach the key or the output. A secret in a path segment is
not redacted.

- Two entries with the same key exit `64` before any request when either baseline flag is set. Split
  them into separate URL files.
- `--baseline` must name one file. A glob is rejected.
- A single-run baseline is rejected for a `--url-file` run, and the reverse.

### NEW and REMOVED endpoints

A changed URL or host shows up as `NEW` (only in this run) and `REMOVED` (only in the baseline).
Read these lines or use `--strict-config`.

| Case | Default | With `--strict-config` |
|------|---------|------------------------|
| `NEW` endpoint | Reported, not gated | Exit `1` |
| `REMOVED` endpoint | Reported, not gated | Exit `1` |
| No endpoint matches and `--fail-on` is set | Exit `3` | Exit `1` |
| Config differs for an endpoint | Warning | Exit `1` for that endpoint, instead of `3` |

Endpoints that did not run because of an interrupt are listed as `NOT RUN`, and the exit code is
`130`. Each endpoint's `exit_code` in `--json` includes the gate's verdict. If any endpoint misses
its `--fail-on-rate` floor, the combined baseline is skipped even when a threshold breach takes
precedence in the exit code. See [the save rules](#when-the-save-is-skipped).

## GitHub Action

The repository is also a composite action. It installs pywrkr, runs the benchmark, renders the
report with `pywrkr summary`, writes the job summary and can comment on the pull request.

```yaml
- uses: actions/checkout@v4

- uses: kurok/pywrkr@v8.0.0
  id: perf
  with:
    url: http://localhost:8080/
    args: -c 50 -d 30
    thresholds: |
      p95 < 500ms
      error_rate < 1%
    baseline: perf/baseline.json
    fail-on: |
      p95 > +10%
    comment-pr: "true"

- run: echo "p95 was ${{ steps.perf.outputs.p95 }}s at ${{ steps.perf.outputs.rps }} req/s"
```

The baseline file must exist: `summary` rejects a missing one (verdict `usage-error`). `fail-on` rules
with an empty `baseline` are rejected in the same way. If an earlier step finds the baseline and there
may be none yet, leave out the rules too:

```yaml
    baseline: ${{ steps.find.outputs.path }}
    fail-on: ${{ steps.find.outputs.path != '' && 'p95 > +10%' || '' }}
```

`comment-pr` needs the permission `pull-requests: write`.

### Inputs

| Input | Default | Description |
|-------|---------|-------------|
| `url` | `""` | Target URL, starting with `http://`, `https://`, `ws://` or `wss://`. Omit only when `args` supplies the target |
| `args` | `""` | Other pywrkr options, for example `-c 50 -d 30 --rate 200`. Split with shell-like quoting, never run by a shell |
| `thresholds` | `""` | Thresholds, one per line |
| `baseline` | `""` | Results file or glob to compare with. It must not name or match a file that this run writes |
| `fail-on` | `""` | Regression rules, one per line. Needs `baseline` |
| `save-baseline` | `""` | Also write this run's results here. Skipped under the [save rules](#when-the-save-is-skipped) |
| `version` | `latest` | pywrkr version to install (for example `8.0.0`), `latest`, or `local` for the checked-out tree |
| `comment-pr` | `false` | Post or update the report on the pull request |
| `comment-author` | `""` | Login whose comment is updated. Empty means the token owner, or `github-actions[bot]` |
| `github-token` | `${{ github.token }}` | Token for the comment |
| `soft-fail` | `false` | Report failures without failing the step |
| `html-report` | `""` | Also write an HTML report here. With two or more `--url-file` entries it writes `name-1.html`, `name-2.html` and so on |
| `results-file` | `pywrkr-results.json` | Where the JSON results go. The folder must exist |
| `summary-file` | `pywrkr-report.md` | Where the markdown report goes |
| `title` | `pywrkr performance report` | Report heading |
| `job-summary` | `true` | Append the report to the job summary |

`results-file`, `summary-file`, `html-report`, `save-baseline`, `baseline`, and the same files in
`args`, must be different files. The step checks this before the benchmark and fails when two are
the same, also through a symlink or a hard link.

The `version` input picks the pywrkr release, independently of the `uses:` tag. Pin it for
reproducible runs.

### Outputs

| Output | Description |
|--------|-------------|
| `passed` | `true` when every threshold passed. Baseline rules do not change it |
| `verdict` | `pass`, `threshold`, `regression`, `export-failed`, `usage-error` or `error` |
| `p50`, `p95`, `p99` | Latency in seconds |
| `rps` | Requests per second |
| `error-rate` | Percentage |
| `total-requests` | Request count |
| `max-sustainable-users` | User count found by `--autofind`, only a lower bound when no step failed. Empty otherwise |
| `results-file` | Path of the JSON results. Empty when the run wrote no result |
| `summary-file` | Path of the markdown report |
| `summary-exit-code` | Exit code of `pywrkr summary`: `0`, `2`, `3`, `4` or `64` |

A value the run did not produce is an empty string. For `--url-file` and `--autofind` runs, the
values follow the [`summary`](#pywrkr-summary) rules.

### When the step fails

- The verdict is not `pass`, unless `soft-fail` is `true`.
- The verdict is `pass` but the benchmark exited non-zero (for example every request failed), unless
  `soft-fail` is `true`.
- The install, input check or benchmark produced no result. `soft-fail` does not apply. A file from
  an earlier run at `results-file` is kept but not reported, and the `results-file` output is empty.

The `verdict` output comes from the `thresholds`, `baseline` and `fail-on` inputs. Gates passed
in `args` (such as `--threshold`, or `--baseline` with `--fail-on`) fail the step through the
benchmark's exit code, while `verdict` can still be `pass`. To gate a `--url-file` run against a
baseline, put `--baseline` and `--fail-on` in `args`: the `baseline` input refuses a `--url-file`
result.

`--autofind` does not take the `thresholds` or `baseline` inputs (verdict `usage-error`). Use
`--max-p95` and `--max-error-rate` in `args`.

### Behaviour and safety

- The runner needs Python 3.11 or newer. Add `actions/setup-python` first if it has an older one.
- The action uses no other actions. It installs pywrkr into a private virtual environment.
- Inputs reach scripts through environment variables. The `url` value is passed last, after `--`,
  so it cannot act as an option. `args` is meant for the workflow author, not for untrusted text.
- GitHub workflow commands are turned off while pywrkr runs, so text from the target cannot forge
  annotations. A plain `run:` step does not have this protection.
- The PR comment is edited in place. Only a comment by the comment author is edited. A GitHub App
  token needs `comment-author: <app-slug>[bot]`, or each run posts a new comment.
- A comment that cannot be posted (for example a read-only token on a fork) is logged and does not
  fail the step. Redirects from the GitHub API are not followed.
