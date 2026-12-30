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
        encoded = base64.b64encode(config.basic_auth.encode()).decode()
        headers["Authorization"] = f"Basic {encoded}"
    if config.cookies:
        headers["Cookie"] = "; ".join(config.cookies)
    return headers
