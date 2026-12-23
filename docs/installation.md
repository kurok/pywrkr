# Installation

This page covers how to install pywrkr with pip, which optional extras exist, and how to run the
container image.

## Requirements

- Python 3.11 or newer.
- The only required dependency is `aiohttp` 3.14 or a later 3.x release. pip installs it for you.

## Install with pip

```bash
pip install pywrkr
pywrkr --help
```

`python -m pywrkr` runs the same program. Use it when the `pywrkr` script is not on your `PATH`.

There is no `--version` option. To print the installed version, run:

```bash
python -c "import pywrkr; print(pywrkr.__version__)"
```

To upgrade, run `pip install --upgrade pywrkr`.

## Optional extras

| Extra | Install | What it adds |
|---|---|---|
| `tui` | `pip install 'pywrkr[tui]'` | `rich`, for the live dashboard (`--live`) |
| `otel` | `pip install 'pywrkr[otel]'` | OpenTelemetry packages, for `--otel-endpoint` |
| `http2` | `pip install 'pywrkr[http2]'` | `httpx` and `h2`, for `--http2` |
| `yaml` | `pip install 'pywrkr[yaml]'` | `pyyaml`, for YAML scenario files and YAML OpenAPI specs |
| `pytest` | `pip install 'pywrkr[pytest]'` | `pytest`, for the [pytest plugin](python-api.md) |
| `all` | `pip install 'pywrkr[all]'` | Everything in the five extras above |

JSON scenario files and JSON OpenAPI specs need no extra. Prometheus export
(`--prom-remote-write`) needs no extra either.

The `otel` extra excludes `opentelemetry-exporter-otlp-proto-http` 1.45.0.

`--http2`, `--live` and `--otel-endpoint` stop with exit code 64 before the run when their extra is
missing.

The package registers the pytest plugin in every install. pytest loads it whenever pywrkr is in the
same environment.

## Install from source

```bash
git clone https://github.com/kurok/pywrkr.git
cd pywrkr
pip install -e '.[dev,lint]'
```

## Container image

The image is published to GitHub Container Registry and to Docker Hub.

```bash
docker pull ghcr.io/kurok/pywrkr:latest
docker pull docker.io/ryabikov/pywrkr:latest
```

The entry point is `pywrkr`, so you pass only the arguments:

```bash
docker run --rm ghcr.io/kurok/pywrkr:latest https://api.example.com/ -c 10 -d 5
```

The image contains the `http2`, `otel`, `tui` and `yaml` extras. It does not contain the `pytest`
extra. It is built for `linux/amd64` and `linux/arm64`.

### Tags

Both registries get the same tags.

| Tag | Example | Points to |
|---|---|---|
| Full version | `7.0.0` | One release |
| Minor line | `7.0` | The newest release of that minor line |
| Commit | short commit SHA, no prefix | One build |
| `latest` | | The newest build from a release tag or from `main` |

`latest` also moves when a change on `main` rebuilds the image. Use a version tag in CI.

### Reports and volumes

The working directory is `/home/pywrkr`. A relative path such as `--json results.json` is written
there and disappears with the container. Mount a directory to keep the file:

```bash
docker run --rm -v "$PWD:/w" -w /w ghcr.io/kurok/pywrkr:latest \
    https://api.example.com/ -c 10 -d 5 --json results.json
```

Scenario files, data files and baselines come in through the same mount.

### User, health check and network

- The container runs as user `pywrkr`, uid 10001. A mounted directory must be writable by that uid.
- The image has a `HEALTHCHECK` that runs `pywrkr --help`.
- `localhost` inside the container is the container itself. To test a server on the host, use
  `--network host` on Linux or `host.docker.internal` on Docker Desktop.
- Pass [environment variables](cli-reference.md#environment-variables) with `docker run -e`.

### Attestations and SBOM

The publish workflow attests the build provenance of each pushed image. The two registries get the
same image digest. The published images also carry an SPDX SBOM for each platform. To check the
provenance with the GitHub CLI:

```bash
gh attestation verify oci://ghcr.io/kurok/pywrkr:7.0.0 --repo kurok/pywrkr
```

The Python base image is pinned by digest. Every Python dependency is pinned by version and sha256
in `requirements-image.txt` (runtime) and `requirements-build.txt` (build). A local
`docker build .` needs BuildKit.

## Next steps

- [CLI reference](cli-reference.md) for every option.
- [Load modes](load-modes.md) to choose how to generate load.
- [CI](ci.md) for the GitHub Action.
