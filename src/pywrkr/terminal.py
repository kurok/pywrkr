"""Make text that did not come from pywrkr safe to print.

Step names, error messages, response headers and file contents can hold escape
sequences or line breaks. Printed unchanged they can erase or forge lines in a
terminal or a CI log. This module has no pywrkr imports so any module can use it.
"""

from __future__ import annotations


def safe_text(value: object, max_length: int | None = None) -> str:
    """Return *value* as text that is safe to print on one terminal or log line.

    Every character for which ``str.isprintable()`` is false (C0 and C1 controls,
    DEL, line and paragraph separators, bidirectional overrides, lone
    surrogates) is replaced by its ``unicode_escape`` form, for example
    ``\\x1b`` or ``\\n``. Ordinary text, including non-ASCII letters, is
    unchanged. This function does not redact secrets: redact first, then call it.

    Args:
        value: The value to convert. Non-strings are converted with ``str()``.
        max_length: If set, the longest result allowed. A longer text keeps
            ``max_length - 3`` characters and ends with ``...``.

    Returns:
        A printable, single-line string.
    """
    text = str(value)
    if not text.isprintable():
        text = "".join(
            c if c.isprintable() else c.encode("unicode_escape").decode("ascii") for c in text
        )
    if max_length is not None and len(text) > max_length:
        text = text[: max(max_length - 3, 0)] + "..."
    return text
