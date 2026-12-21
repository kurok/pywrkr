# Builder: the build tool and the backend come from requirements-build.txt,
# pinned by version and sha256 as in publish.yml. --no-isolation stops `build`
# from resolving setuptools and wheel from the index into a throwaway
# environment, and --network=none makes the build step fail if anything still
# tries to reach one. The runtime stage has no build tooling in it.
# requirements-build.txt is compiled for 3.12 and accepted on 3.13 because no
# pin carries a python_version marker at or above 3.12 (a test checks that).
# BuildKit is required for RUN --network=none.
FROM python:3.13-alpine@sha256:1a63a53928ce53d2b0baf08092a703f4840ac5dfbd61fd48802dbf48e08c801e AS builder

WORKDIR /build
COPY requirements-build.txt ./
RUN pip install --no-cache-dir --require-hashes --only-binary :all: --no-deps \
        -r requirements-build.txt
COPY pyproject.toml README.md LICENSE ./
COPY src/ src/
RUN --network=none python -m build --wheel --no-isolation --outdir dist/

# Runtime.
#
# 3.13 rather than 3.15-rc: the published image ran an RC interpreter, which
# has no prebuilt musllinux wheels, so aiohttp and its C extensions were
# compiled from source at build time. pyproject declares requires-python
# >= 3.11, so nothing here needs an unreleased interpreter.
#
# The base image is pinned by digest, and so is every Python package installed
# in either stage. A floating tag makes the build-provenance attestation attest
# to inputs that can change underneath it.
FROM python:3.13-alpine@sha256:1a63a53928ce53d2b0baf08092a703f4840ac5dfbd61fd48802dbf48e08c801e

LABEL org.opencontainers.image.source="https://github.com/kurok/pywrkr"
LABEL org.opencontainers.image.description="pywrkr — Python HTTP benchmarking tool"
LABEL org.opencontainers.image.licenses="MIT"

# Everything is installed with the interpreter's own pip, so the runtime image
# carries no extra tooling.
#
# The dependencies come from requirements-image.txt, pinned by version and
# sha256 (#342): --require-hashes makes pip refuse anything the index serves
# that is not the pinned artifact, and --only-binary refuses to compile, so
# the image's Python stack is a function of the repository rather than of the
# index on the day of the build. The file is compiled from
# requirements-image.in -- pywrkr's requirements plus the http2, otel, tui and
# yaml extras every documented CLI flag needs (#340) -- and its header carries
# the regenerate command.
#
# The pywrkr wheel itself is built from this checkout in the builder stage, so
# it has no index hash; --no-deps keeps pip from resolving anything for it.
# `pip check` then fails the build if an installed package's own requirements
# are unmet -- it reads pywrkr's base requirements only, not its extras, so
# the extras are guarded by tests/test_docker_pinned_deps.py and by the
# import probe in .github/scripts/check-image.sh.
COPY requirements-image.txt /tmp/
COPY --from=builder /build/dist/*.whl /tmp/
RUN pip install --no-cache-dir --require-hashes --only-binary :all: --no-deps \
        -r /tmp/requirements-image.txt \
    && pip install --no-cache-dir --no-deps /tmp/*.whl \
    && pip check \
    && rm /tmp/*.whl /tmp/requirements-image.txt

# A load generator has no reason to be uid 0. It opens sockets and writes
# reports; neither needs root, and this one runs on Fargate.
RUN adduser -D -u 10001 pywrkr
USER pywrkr

# The runtime user is non-root, so the working directory has to be one it can
# write to: under the base image's "/" a relative --json/--csv/--html-report
# path fails with PermissionError after the benchmark has already run.
# adduser created /home/pywrkr owned by the user, so no mkdir or chown.
WORKDIR /home/pywrkr

# --help, not --version: pywrkr has no --version flag, so that check would
# have failed on every probe and marked the container permanently unhealthy.
# This proves the entrypoint is installed and importable, which is the most a
# CLI image can usefully assert.
HEALTHCHECK --interval=30s --timeout=5s --retries=3 \
  CMD pywrkr --help > /dev/null 2>&1 || exit 1

ENTRYPOINT ["pywrkr"]
