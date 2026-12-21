# The multi-region stack's image, built by infra/multi-region/jenkins/Jenkinsfile
# with the repository root as the context and pushed to ECR. It follows the
# root Dockerfile: the same digest-pinned base, a hashed build, and hashed
# runtime dependencies (#503, #532). Nothing is installed from the index
# without a version and a sha256.
# BuildKit is required for RUN --network=none.

# Builder: the build tool and the backend come from requirements-build.txt,
# pinned by version and sha256. --no-isolation stops `build` from resolving
# setuptools and wheel from the index into a throwaway environment, and
# --network=none makes the build step fail if anything still tries to reach
# one. requirements-build.txt is compiled for 3.12 and accepted on 3.13
# because no pin carries a python_version marker at or above 3.12 (a test
# checks that).
FROM python:3.13-alpine@sha256:1a63a53928ce53d2b0baf08092a703f4840ac5dfbd61fd48802dbf48e08c801e AS builder

WORKDIR /build
COPY requirements-build.txt ./
RUN pip install --no-cache-dir --require-hashes --only-binary :all: --no-deps \
        -r requirements-build.txt
COPY pyproject.toml README.md LICENSE ./
COPY src/ src/
RUN --network=none python -m build --wheel --no-isolation --outdir dist/

# Runtime. Stable 3.13 rather than 3.15-rc: it has prebuilt musllinux wheels
# for aiohttp and its C extensions, so no toolchain is installed and nothing
# is compiled. Keep the digest in step with the root Dockerfile.
FROM python:3.13-alpine@sha256:1a63a53928ce53d2b0baf08092a703f4840ac5dfbd61fd48802dbf48e08c801e

# The dependencies come from requirements-image.txt, the root image's lock,
# pinned by version and sha256. It covers pywrkr's requirements and the http2,
# otel, tui and yaml extras, so the [otel] extra (OpenTelemetry
# observability) is in it. --require-hashes refuses anything the index serves
# that is not the pinned artifact, and --only-binary refuses to compile.
# The pywrkr wheel is built from this checkout in the builder stage, so it has
# no index hash; --no-deps keeps pip from resolving anything for it, and
# `pip check` fails the build if an installed package's requirements are unmet.
COPY requirements-image.txt /tmp/
COPY --from=builder /build/dist/*.whl /tmp/
RUN pip install --no-cache-dir --root-user-action=ignore --require-hashes --only-binary :all: --no-deps \
        -r /tmp/requirements-image.txt \
    && pip install --no-cache-dir --root-user-action=ignore --no-deps /tmp/*.whl \
    && pip check \
    && rm /tmp/*.whl /tmp/requirements-image.txt

COPY infra/multi-region/scenarios/ /scenarios/

ENTRYPOINT ["pywrkr"]
