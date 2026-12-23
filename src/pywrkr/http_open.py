"""Blocking HTTP requests to a URL that may hold a password.

Shared by the Prometheus push and the download of an OpenAPI spec, so that the
rules on where a credential goes are the same for both.
"""

from __future__ import annotations

import base64
import ssl
import urllib.request
from typing import Any
from urllib.parse import unquote, urlsplit, urlunsplit


def split_userinfo(url: str) -> tuple[str, str | None]:
    """Split ``user:password@`` off *url*, to send it as HTTP Basic instead.

    urllib reads the authority of ``http://user:pw@host`` itself and, with no
    explicit port, fails with a message that quotes the password.

    Returns:
        The URL without userinfo, and a ``Basic ...`` header value. The value is
        ``None`` without userinfo, and for ``http://@host`` and ``http://:@host``,
        which name no user and no password.

    Raises:
        ValueError: *url* does not parse (``http://[::1:x``). A ``UnicodeError``
            (a ValueError) means that the userinfo is not valid UTF-8.
    """
    parts = urlsplit(url)
    userinfo, at, host = parts.netloc.rpartition("@")
    if not at:
        return url, None
    clean = urlunsplit(parts._replace(netloc=host))
    user, _, password = userinfo.partition(":")
    if not user and not password:
        return clean, None
    # Strict: a bad escape (%FF) must be an error, not send a wrong password.
    credentials = f"{unquote(user, errors='strict')}:{unquote(password, errors='strict')}"
    return clean, f"Basic {base64.b64encode(credentials.encode()).decode('ascii')}"


def open_http_only(
    request: urllib.request.Request,
    timeout: float,
    redirect_handler: urllib.request.HTTPRedirectHandler,
    context: ssl.SSLContext | None = None,
) -> Any:
    """Open *request* with http and https only (no file, ftp or data handlers).

    Any other scheme is a ``URLError``. *redirect_handler* decides what happens
    on a 3xx. The environment proxy settings apply.
    """
    opener = urllib.request.OpenerDirector()
    for handler in (
        urllib.request.ProxyHandler(),
        urllib.request.HTTPHandler(),
        urllib.request.HTTPSHandler(context=context),
        urllib.request.HTTPDefaultErrorHandler(),
        urllib.request.HTTPErrorProcessor(),
        urllib.request.UnknownHandler(),
        redirect_handler,
    ):
        opener.add_handler(handler)
    return opener.open(request, timeout=timeout)  # nosec B310
