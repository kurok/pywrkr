"""Make text that did not come from pywrkr safe to put in a markdown report.

Titles, file names, threshold expressions and config values can hold markup.
Inserted unchanged into a job summary or a pull request comment they can add
links and images, notify people, or hide the rest of the report (#543).
"""

from __future__ import annotations

import re

from pywrkr.terminal import safe_text

_ZERO_WIDTH_SPACE = "\u200b"

# An underscore between two letters or digits is never emphasis, so metric names
# such as error_rate stay readable in the source.
_MARKUP = re.compile(r"[\\`*\[\]<&~|]|(?<![A-Za-z0-9])_|_(?![A-Za-z0-9])")
_AUTOLINK = re.compile(r"(?i)(?:(?<=[a-z])(:)(?=//)|(?<=www)(\.))")
# GitHub looks for these in the rendered text, where a backslash is already gone.
_GITHUB_REFERENCE = re.compile(r"(?i)[@#]|\bGH-(?=\d)|/(?:issues|pull|discussions)/(?=\d)")


def inline_text(value: object) -> str:
    """Return *value* as one line of plain text for a paragraph, heading or table cell.

    Markup is backslash-escaped, line breaks and control characters are written
    as visible escapes, and a zero-width space keeps ``@name``, ``#1``, ``GH-1``
    and ``$x$`` from becoming a mention, an issue reference or a formula. GitHub
    still links a commit SHA or a CVE number to its own page for it.
    """
    text = _MARKUP.sub(r"\\\g<0>", safe_text(value))
    text = _AUTOLINK.sub(r"\\\g<0>", text)
    text = _GITHUB_REFERENCE.sub(rf"\g<0>{_ZERO_WIDTH_SPACE}", text)
    # A formula still renders with the space on one side of the dollar only.
    return text.replace("$", f"{_ZERO_WIDTH_SPACE}${_ZERO_WIDTH_SPACE}")


def code_span(value: object, *, limit: "int | None" = None, in_table: bool = False) -> str:
    """Return *value* as one code span, in which GitHub renders no markup or mentions.

    Args:
        value: The text. None or an empty string gives ``n/a``.
        limit: If set, the text is cut to this many characters.
        in_table: Escape ``|``, which ends a table cell even inside a code span.
    """
    text = "" if value is None else str(value)
    if not text:
        return "`n/a`"
    # A backtick would end the span early.
    text = safe_text(text.replace("`", "'"), max_length=limit)
    if in_table:
        text = text.replace("|", "\\|")
    return f"`{text}`"
