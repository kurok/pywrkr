"""Make text that did not come from pywrkr safe to print.

Step names, error messages, response headers and file contents can hold escape
sequences or line breaks. Printed unchanged they can erase or forge lines in a
terminal or a CI log. This module has no pywrkr imports so any module can use it.
"""

from __future__ import annotations

import re

# An escape that a cut left unfinished at the end of the text.
_PARTIAL_ESCAPE = re.compile(r"\\(?:x[0-9a-f]?|u[0-9a-f]{0,3}|U[0-9a-f]{0,7})?$")


def safe_text(value: object, max_length: int | None = None) -> str:
    """Return *value* as text that is safe to print on one terminal or log line.

    Every character for which ``str.isprintable()`` is false (C0 and C1 controls,
    DEL, line and paragraph separators, bidirectional overrides, lone
    surrogates) is replaced by its ``unicode_escape`` form, for example
    ``\\x1b`` or ``\\n``. Ordinary text, including non-ASCII letters, is
    unchanged. Backslashes are not escaped, so a literal ``\\x1b`` in the input
    cannot be told from an escaped ESC. This function does not redact secrets:
    redact first, then call it.

    Args:
        value: The value to convert. Non-strings are converted with ``str()``.
        max_length: If set, the longest result allowed. A longer text keeps
            ``max_length - 3`` characters (never cutting inside an escape) and ends
            with ``...``; below 4 it is cut to ``max_length`` characters, no marker.

    Returns:
        A printable, single-line string.
    """
    text = str(value)
    if not text.isprintable():
        text = "".join(
            c if c.isprintable() else c.encode("unicode_escape").decode("ascii") for c in text
        )
    if max_length is not None and len(text) > max_length:
        if max_length < 4:
            return text[: max(max_length, 0)]
        text = _PARTIAL_ESCAPE.sub("", text[: max_length - 3]) + "..."
    return text
