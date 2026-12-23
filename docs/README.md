# pywrkr documentation

This folder is the reference for pywrkr. It changes together with the code, so each release tag
carries the documentation for that release. For step-by-step guides, see the
[wiki](https://github.com/kurok/pywrkr/wiki).

## Use pywrkr

| Page | Contents |
|------|----------|
| [Installation](installation.md) | Python version, extras, container image |
| [Command-line reference](cli-reference.md) | Every option, exit codes, credentials, TLS, environment variables |
| [Load modes](load-modes.md) | Duration, request count, virtual users, rates, traffic profiles, autofind, URL files |
| [Scenarios](scenarios.md) | Multi-step flows, assertions, extraction, test data, template functions, sessions |
| [Importing](importing.md) | Scenarios from HAR recordings and OpenAPI documents |
| [Protocols](protocols.md) | Connections, HTTP/2, redirects, WebSocket, latency breakdown |
| [Distributed mode](distributed.md) | One master and several workers |

## Read and use the results

| Page | Contents |
|------|----------|
| [Output](output.md) | Terminal report, JSON keys, CSV, HTML |
| [Observability](observability.md) | OpenTelemetry, Prometheus Pushgateway, live streaming, tags |
| [CI](ci.md) | Thresholds, baselines, `compare`, `summary`, GitHub Action |
| [Python API and pytest](python-api.md) | `run()`, `arun()`, `Result`, the pytest plugin |

## Work on pywrkr

| Page | Contents |
|------|----------|
| [Architecture](architecture.md) | Modules and how a run flows through them |
| [Contributing](../CONTRIBUTING.md) | Setup, tests, pull requests |
| [Infrastructure](../infra/README.md) | Terraform and Jenkins on AWS |
| [Review progress for issues 646–692](review-646-692.md) | Draft scope, test results and what main has fixed since |

`superpowers/` holds the original design notes for the multi-region infrastructure. They are a
historical record and do not describe the current code.
