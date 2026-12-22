#!/usr/bin/env bash
# Run the installed console script and its targets in the same isolated container.
set -euo pipefail
suite="$(cd "$(dirname "$0")" && pwd)"
image="${1:?usage: tests/docker_cli/run.sh IMAGE}"

# The key exists only for this test. Stream it over stdin so a non-root container
# can use it without making a host key file world-readable.
openssl req -x509 -newkey rsa:2048 -nodes -days 1 -subj /CN=localhost \
  -addext 'subjectAltName=IP:127.0.0.1' -keyout /dev/stdout -out /dev/stdout 2>/dev/null |
  docker run --rm -i --network none --mount "type=bind,src=$suite,dst=/suite,readonly" \
    --entrypoint python "$image" -B /suite/run.py
