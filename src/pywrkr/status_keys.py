"""Turn server-chosen status codes into a small, fixed set of keys (#542).

A target picks its status codes: HTTP/1.1 allows any three digits and the
HTTP/2 client passes on any integer. Used verbatim they would fill the capped
error breakdown and push later, real errors into ``[other errors]``.
"""

from __future__ import annotations

import re
from http import HTTPStatus

#: The ``status_codes`` entry for anything that is not three digits.
OTHER_STATUS = 0

_REGISTERED = frozenset(int(status) for status in HTTPStatus)

# Error keys that end in a status, as they arrive from a distributed worker.
_STATUS_KEY = re.compile(
    r"(HTTP |ws_handshake_|WSHandshake |AssertStatus: expected -?[0-9]+, got )(-?[0-9]+)"
)


def status_code_key(status: int) -> int:
    """The ``status_codes`` key for *status*: itself when it is three digits."""
    return status if 100 <= status <= 999 else OTHER_STATUS


def status_label(status: int) -> str:
    """How *status* is named inside an error key.

    A registered code (``http.HTTPStatus``) keeps its number; the rest are
    grouped by class.
    """
    if status in _REGISTERED:
        return str(status)
    if 100 <= status <= 599:
        return f"{status // 100}xx (unregistered)"
    return "other"


def status_code_name(code: int) -> str:
    """How a ``status_codes`` key is shown in a report."""
    return "other" if code == OTHER_STATUS else str(code)


def normalize_status_key(key: str) -> str:
    """Apply :func:`status_label` to an error key built elsewhere."""
    match = _STATUS_KEY.fullmatch(key)
    if match is None:
        return key
    prefix, digits = match.groups()
    # Length first: int() of a very long digit string raises ValueError.
    return prefix + (status_label(int(digits)) if len(digits) <= 4 else "other")
