# pywrkr

[![CI](https://github.com/kurok/pywrkr/actions/workflows/python-package.yml/badge.svg)](https://github.com/kurok/pywrkr/actions/workflows/python-package.yml)
[![CodeQL](https://github.com/kurok/pywrkr/actions/workflows/codeql.yml/badge.svg)](https://github.com/kurok/pywrkr/actions/workflows/codeql.yml)
[![Latest release](https://img.shields.io/github/v/release/kurok/pywrkr)](https://github.com/kurok/pywrkr/releases/latest)
[![Python versions](https://img.shields.io/pypi/pyversions/pywrkr)](https://pypi.org/project/pywrkr/)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
[![codecov](https://codecov.io/gh/kurok/pywrkr/graph/badge.svg)](https://codecov.io/gh/kurok/pywrkr)

pywrkr is an HTTP and WebSocket load-testing tool written in Python. Point it at a URL and it
reports latency percentiles, throughput, status codes and errors. It can also check the results
against limits, so a CI job fails when the service is too slow.

It runs as a command, as a Python library, as a pytest plugin and as a GitHub Action.

![Benchmarking an HTTP endpoint with pywrkr: a live requests/sec counter during the run, then a full report with latency percentiles, a status-code breakdown, and a throughput timeline](https://raw.githubusercontent.com/kurok/pywrkr/main/docs/assets/demo.gif)

<sub>Recorded with [asciinema](https://asciinema.org) + [agg](https://github.com/asciinema/agg) — regenerate with `docs/record-demo.sh`.</sub>

## Install

pywrkr needs Python 3.11 or newer.

```bash
pip install pywrkr
```

Optional features come as extras:

| Extra | Adds |
|-------|------|
| `pywrkr[http2]` | HTTP/2 load with `--http2` |
| `pywrkr[otel]` | OpenTelemetry export with `--otel-endpoint` |
| `pywrkr[tui]` | Live dashboard with `--live` |
| `pywrkr[yaml]` | YAML scenario files and OpenAPI documents |
| `pywrkr[pytest]` | pytest, for the bundled plugin |
| `pywrkr[all]` | All of the above |

There is also a container image, `ghcr.io/kurok/pywrkr`. See
[Installation](https://github.com/kurok/pywrkr/blob/main/docs/installation.md).

## Quick start

```bash
# 10 connections for 5 seconds
pywrkr http://localhost:8080/ -c 10 -d 5

# Exactly 1,000 requests over 50 connections
pywrkr http://localhost:8080/ -n 1000 -c 50

# 200 virtual users for 5 minutes, started over 30 seconds, about 1 second between requests
pywrkr http://localhost:8080/ -u 200 -d 300 --ramp-up 30 --think-time 1

# A constant 500 requests per second
pywrkr http://localhost:8080/ --rate 500 -c 50 -d 30

# Fail with exit code 2 when a limit is broken
pywrkr http://localhost:8080/ -d 30 --threshold "p95 < 300ms" --threshold "error_rate < 1%"

# Save the results
pywrkr http://localhost:8080/ -d 30 --json results.json --html-report report.html
```

Two defaults to know before you read the numbers:

- **Redirects are measured, not followed.** Use `--follow-redirects` to follow them.
- **TLS certificates are not verified.** Use `--ssl-verify` to check them. pywrkr refuses to send
  credentials over unverified TLS. See
  [TLS verification](https://github.com/kurok/pywrkr/blob/main/docs/cli-reference.md#tls-verification).

Only test systems that you own or have permission to test.

## What it can do

| Task | How | Reference |
|------|-----|-----------|
| Run for a time or for a number of requests | `-d`, `-n` | [Load modes](https://github.com/kurok/pywrkr/blob/main/docs/load-modes.md) |
| Simulate users with think time and ramp-up | `-u` | [Load modes](https://github.com/kurok/pywrkr/blob/main/docs/load-modes.md) |
| Hold, ramp or shape a request rate | `--rate`, `--rate-ramp`, `--traffic-profile` | [Load modes](https://github.com/kurok/pywrkr/blob/main/docs/load-modes.md) |
| Find the highest load a server sustains | `--autofind` | [Load modes](https://github.com/kurok/pywrkr/blob/main/docs/load-modes.md) |
| Test several endpoints from a file | `--url-file` | [Load modes](https://github.com/kurok/pywrkr/blob/main/docs/load-modes.md) |
| Run multi-step flows with extracted values and test data | `--scenario`, `--data` | [Scenarios](https://github.com/kurok/pywrkr/blob/main/docs/scenarios.md) |
| Build a test from a browser recording or an API spec | `har-import`, `openapi-import` | [Importing](https://github.com/kurok/pywrkr/blob/main/docs/importing.md) |
| Test HTTP/2 and WebSocket services | `--http2`, `ws://` URLs | [Protocols](https://github.com/kurok/pywrkr/blob/main/docs/protocols.md) |
| Generate load from several machines | `--master`, `--worker` | [Distributed mode](https://github.com/kurok/pywrkr/blob/main/docs/distributed.md) |
| Write JSON, CSV and HTML reports | `--json`, `--csv`, `--html-report` | [Output](https://github.com/kurok/pywrkr/blob/main/docs/output.md) |
| Send metrics to OpenTelemetry or a Prometheus Pushgateway | `--otel-endpoint`, `--prom-remote-write` | [Observability](https://github.com/kurok/pywrkr/blob/main/docs/observability.md) |
| Gate a CI job on limits or on a baseline | `--threshold`, `--baseline`, `--fail-on` | [CI](https://github.com/kurok/pywrkr/blob/main/docs/ci.md) |

## Use it from Python

```python
import pywrkr

result = pywrkr.run("http://localhost:8080/health", connections=50, duration=30)

assert result.percentiles.p95 < 0.3  # seconds
assert result.error_rate < 1.0  # percent
```

`pywrkr.arun()` is the async version. A pytest plugin turns limits into ordinary tests. See
[Python API and pytest](https://github.com/kurok/pywrkr/blob/main/docs/python-api.md).

## Use it in GitHub Actions

```yaml
- uses: kurok/pywrkr@v6.0.0
  with:
    url: https://staging.example.com/health
    args: -c 20 -d 30
    thresholds: |
      p95 < 300ms
      error_rate < 1%
```

See [GitHub Action](https://github.com/kurok/pywrkr/blob/main/docs/ci.md#github-action) for all inputs and outputs.

## Exit codes

| Code | Meaning |
|------|---------|
| `0` | The run was clean |
| `1` | The run failed after it started, for example every request failed |
| `2` | A `--threshold` was breached, or `--autofind` found no sustainable load |
| `3` | A `--fail-on` rule found a regression, or could not be evaluated |
| `4` | Only the metrics export failed |
| `64` | The command line, or a file it names, is invalid. No request was sent |
| `130` | SIGINT or SIGTERM interrupted the run |

See [Exit codes](https://github.com/kurok/pywrkr/blob/main/docs/cli-reference.md#exit-codes) for every case and the order of precedence.

## Documentation

- [Documentation index](https://github.com/kurok/pywrkr/blob/main/docs/README.md): the reference, versioned with the code
- [Command-line reference](https://github.com/kurok/pywrkr/blob/main/docs/cli-reference.md): every option and environment variable
- [Wiki](https://github.com/kurok/pywrkr/wiki): step-by-step guides, starting with
  [Your First Test](https://github.com/kurok/pywrkr/wiki/Your-First-Test)
- [Examples](https://github.com/kurok/pywrkr/blob/main/examples/README.md): scenario files, sample output and scripts
- [Infrastructure](https://github.com/kurok/pywrkr/blob/main/infra/README.md): run pywrkr on AWS with Terraform and Jenkins
- [Changelog](https://github.com/kurok/pywrkr/blob/main/CHANGELOG.md) and
  [upgrade notes](https://github.com/kurok/pywrkr/wiki/Upgrading)

## Contributing

Read the [contributing guide](https://github.com/kurok/pywrkr/blob/main/CONTRIBUTING.md) and the
[architecture overview](https://github.com/kurok/pywrkr/blob/main/docs/architecture.md). Report security problems as described in the
[security policy](https://github.com/kurok/pywrkr/blob/main/SECURITY.md). This project follows a
[code of conduct](https://github.com/kurok/pywrkr/blob/main/CODE_OF_CONDUCT.md).

## License

[MIT](https://github.com/kurok/pywrkr/blob/main/LICENSE)
