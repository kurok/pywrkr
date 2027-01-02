# Contributing to pywrkr

This guide explains how to set up the project, make a change and get it merged.

## Getting started

### Prerequisites

- Python 3.11 or newer
- Git
- [uv](https://docs.astral.sh/uv/) (used by CI; plain `pip` also works)

### Development setup

```bash
git clone https://github.com/kurok/pywrkr.git
cd pywrkr

uv venv
uv pip install -e ".[dev,lint]" pre-commit

# Install the hooks. CI runs the same hooks on all files.
uv run pre-commit install

# Check that everything works
uv run pytest
```

Add the `otel`, `tui` or `security` extra when you work on those parts, for example
`uv pip install -e ".[dev,lint,otel,tui,security]"`.

### Project structure

```
pywrkr/
  src/
    pytest_pywrkr.py        pytest plugin (top-level module)
    pywrkr/
      __init__.py, api.py   public Python API
      __main__.py, main.py  CLI and argument validation
      config.py             data structures, defaults, scenario loading, TLS settings
      workers.py            worker coroutines and benchmark runners
      backends.py           HTTP/1.1 (aiohttp) and HTTP/2 (httpx) backends
      h2_pool.py            HTTP/2 connection pool that respects stream limits
      websockets.py         WebSocket mode
      traffic_profiles.py   traffic profiles and rate limiter
      templating.py         scenario variables and extraction
      feeders.py            data sets for scenarios
      assertions.py         scenario step assertions
      multi_url.py, multi_types.py, multi_baseline.py   --url-file mode and its baselines
      distributed.py        master/worker mode
      compare.py, ci.py     baseline comparison and CI summary
      reporting.py          output, exports, HTML report
      markdown.py, svg_charts.py, terminal.py, streaming.py   report helpers, live export
      har_import.py, openapi_import.py                        importers
      netguard.py, redirects.py, user_regex.py                safety helpers
      status_keys.py, exit_codes.py                           shared constants
      templates/            HTML report template
  tests/                    unit and integration tests
  docs/                     reference documentation
  examples/                 sample files
  action.yml, action/       GitHub Action
  infra/                    Terraform, Jenkins pipelines
  Dockerfile                container image
  .github/workflows/        CI and release workflows
```

[docs/architecture.md](docs/architecture.md) explains how the parts fit together.

## How to contribute

### Reporting bugs and suggesting features

Check the existing [issues](https://github.com/kurok/pywrkr/issues) first. Then open a
**Bug Report** (include your pywrkr and Python versions, OS and steps to reproduce) or a
**Feature Request** (describe the use case and expected behaviour). Report security problems
privately, as described in [SECURITY.md](SECURITY.md).

### Submitting code

1. Fork the repository.
2. Create a branch from `main`. Use one of these prefixes: `feature/`, `fix/`, `refactor/`,
   `chore/`, `docs/`, `test/`, `ci/`, `release/`, `hotfix/`. Do not use `feat/`.
3. Make focused commits. Add tests and documentation.
4. Run the [checks](#checks).
5. Push the branch and open a pull request.

## Code guidelines

### Style

- Follow the patterns already in the code.
- Keep functions focused.
- Add type hints to new public functions and methods, and Google-style docstrings to the public API.
- `ruff` formats and lints. The line length is 100.

### Documentation

- Document every CLI flag in [docs/cli-reference.md](docs/cli-reference.md).
- Topic pages live in [docs/](docs/). `README.md` is a short overview.
- How-to guides live in the [wiki](https://github.com/kurok/pywrkr/wiki).
- `tests/test_main_validation.py` checks that every long option appears in `docs/cli-reference.md`.

### Testing

- Add tests for new features and bug fixes.
- Tests run in parallel (`pytest-xdist`, `-n 7` by default). They must not depend on shared state
  or fixed ports.
- Integration tests use real aiohttp test servers on random ports.
- In timing-sensitive tests, assert on the total elapsed time, not on single intervals.
- Coverage of `src/pywrkr` must stay at 85% or more.

### CLI tests

Run the parser tests with `uv run pytest tests/test_cli_option_contract.py -n 0`.
Each command has its own option inventory, including short names and aliases.

To test the packaged command, use Docker and OpenSSL from the repository root.

```bash
docker build -t pywrkr:cli-test .
tests/docker_cli/run.sh pywrkr:cli-test
```

The runner mounts only the test directory read-only and streams a temporary TLS certificate and
key into the container. All targets, metrics receivers, and worker processes run on loopback with
external networking disabled. The suite needs no AWS account or credentials. It checks requests,
reports and exit codes, then lists the option count for each command. A usage error does not count
toward option coverage.

When adding a flag, add its expected value to the parser tests and exercise it in
`tests/docker_cli/run.py` or `tests/docker_cli/subcommands.py`. The Docker pull request job runs the
suite on the native Linux image.

## Checks

These are the commands CI runs.

```bash
uv run ruff format --check .        # use "uv run ruff format ." to fix
uv run ruff check .                 # add --fix to fix
uv run pytest --cov                 # tests with the coverage floor
uv run python -m mypy src/pywrkr/ --ignore-missing-imports --disable-error-code import-untyped
uv run pre-commit run --all-files

# needs the security extra
uv run python -m bandit -r src/pywrkr/ -c pyproject.toml
uv run python -m pip_audit
```

Other useful test commands:

```bash
uv run pytest tests/test_pywrkr.py::TestTrafficProfiles -v   # one class
uv run pytest -n 0 -v                                        # sequential, for debugging
uv run pytest tests/test_pywrkr.py::TestOtelExport -v        # needs the otel extra
```

### CI

`python-package.yml` runs on every pull request and on pushes to `main`. Its jobs are `lint`,
`pre-commit`, `test` (Ubuntu, Python 3.14, with coverage), `test-otel`, `typecheck`, `security`,
`release-build` and the gate `all-checks-pass`. CodeQL also runs.

`test-otel` runs the whole suite with the `otel` extra and Terraform, and fails when a test skips
itself for a reason that `.github/scripts/check_skipped_tests.py` does not list. If your test needs
another optional package, add the package to the `dev` extra.

Other workflows run when their files change: `action-test.yml` (the GitHub Action),
`docker-publish.yml` (root image) and `multi-region-image.yml` (the image in
`infra/multi-region/`).

The macOS tests (`macos-tests.yml`, Python 3.15) run before a release. You can start them by hand:
`gh workflow run macos-tests.yml --ref main`.

## Commit messages

- Use [Conventional Commits](https://www.conventionalcommits.org/): `type: description`.
- Common types: `feat`, `fix`, `refactor`, `test`, `docs`, `chore`, `ci`.
- `feat` maps to a MINOR release, `fix` to PATCH, and a breaking change (`!`) to MAJOR.
- Keep the first line under 72 characters.

## Pull requests

- Say what changes and why, and link related issues (`Fixes #42`).
- One feature or fix per pull request.
- Keep CI green and resolve all review threads. History is linear: squash or rebase merges only.

## Known technical debt

`worker`, `user_worker` and `scenario_worker` in `workers.py` share the same benchmark loop
(rate limiting, duration tracking, stats recording) but are three separate copies. A change to the
loop in one must be mirrored in the other two. Each function has a `NOTE:` in its docstring.
The plan is to extract one loop function once a performance regression suite exists
(see issue #123).

## Release process

The maintainers make releases.

1. Set `version` in `pyproject.toml`. `__version__` is read from the installed package metadata,
   so there is no second place to change.
2. Push a `vX.Y.Z` tag that matches that version.
3. `release.yml` checks the version and creates the GitHub Release. `publish.yml` runs the macOS
   tests and then publishes to PyPI. `docker-publish.yml` publishes the images to
   `ghcr.io/kurok/pywrkr` and `docker.io/ryabikov/pywrkr`.
4. After the Docker push, [published image QA](tests/release_qa/README.md) exercises both
   registries, checks the HTML reports in Chrome and publishes the verified results to the
   wiki. Check the Docker workflow through its final publication job.

## Response times

The project is maintained on a best-effort basis. Expect issue triage and pull request review
within 7 days, and an acknowledgment of security reports within 48 hours. After 7 days without a
response, a polite ping is welcome.

## Questions

Open a [discussion](https://github.com/kurok/pywrkr/discussions) or an issue.
