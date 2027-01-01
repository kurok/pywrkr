"""Request headers shared by HTTP workers and WebSocket handshakes."""

from __future__ import annotations

import base64
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pywrkr.config import BenchmarkConfig


def build_request_headers(config: BenchmarkConfig) -> dict[str, str]:
    """Copy the configured headers and add Basic auth and cookies if configured."""
    headers = dict(config.headers)
    if config.basic_auth:
        # The escape stands for a byte of the command line that is not UTF-8.
        raw = config.basic_auth.encode("utf-8", "surrogateescape")
        encoded = base64.b64encode(raw).decode()
        headers["Authorization"] = f"Basic {encoded}"
    if config.cookies:
        headers["Cookie"] = "; ".join(config.cookies)
    return headers
