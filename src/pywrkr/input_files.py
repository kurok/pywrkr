"""Read the files that a user names, with the same rules and messages for all.

A pipe such as ``<(cmd)`` is accepted like a regular file, text is UTF-8 with or
without a byte order mark, and every failure has a one-line message.
"""

from __future__ import annotations

import csv
import io
from collections.abc import Generator, Iterator


def _named_error(exc: Exception, path: str, what: str) -> Exception:
    """The same kind of error, with a message for the user in place of the errno text."""
    if isinstance(exc, FileNotFoundError):
        return FileNotFoundError(f"{what} not found: {path}")
    if isinstance(exc, OSError):
        reason = exc.strerror or type(exc).__name__
        return type(exc)(f"{what} {path}: cannot be read: {reason}")
    if isinstance(exc, UnicodeDecodeError):
        return ValueError(f"{what} {path}: not UTF-8 text: {exc}")
    return ValueError(f"{what} {path!r}: cannot be read: {exc}")  # a NUL in the path


def read_input_bytes(path: str, what: str) -> bytes:
    """Return the content of the file at *path*, unchanged.

    Args:
        path: The path that the user gave.
        what: What the message calls the file, for example ``"Post file"``.

    Raises:
        OSError: The file cannot be read. It is a ``FileNotFoundError`` when there is
            no such file.
        ValueError: The path is not valid.
    """
    try:
        with open(path, "rb") as handle:
            return handle.read()
    except (OSError, ValueError) as exc:
        raise _named_error(exc, path, what) from None


def read_input_text(
    path: str, what: str, *, newline: "str | None" = None, shown: "str | None" = None
) -> str:
    """Return the text of the UTF-8 file at *path*, without a byte order mark.

    Args:
        path: The path that the user gave.
        what: What the message calls the file, for example ``"URL file"``.
        newline: As for :func:`open`. The default turns every line end into ``\\n``.
        shown: What the message prints as the path, when *path* may hold a secret.

    Raises:
        OSError: As for :func:`read_input_bytes`.
        ValueError: The path is not valid, or the file is not UTF-8 text.
    """
    try:
        with open(path, "r", encoding="utf-8-sig", newline=newline) as handle:
            return handle.read()
    except (OSError, ValueError) as exc:
        raise _named_error(exc, shown or path, what) from None


def iter_csv(
    text: str, source: str, *, whitespace_as_blank: bool = False
) -> Generator[tuple[int, list[str]], None, None]:
    """Yield ``(line number, values)`` for each record of a CSV text.

    The line number is that of the record's last line. A value may be as long as
    the text itself: the limit of the ``csv`` module is raised until the generator
    ends or is closed.

    With *whitespace_as_blank*, unquoted whitespace-only lines also yield empty
    records. Quoted whitespace and records with delimiters retain their values.

    Raises:
        ValueError: A quoted value is not closed, or has text after its closing
            quote. The message starts with *source* and names the line where the
            record starts.
    """
    # strict: without it, an unclosed quote takes in the rest of the file. The
    # text keeps its line ends, which a quoted value may contain.
    stream = io.StringIO(text, newline="")
    raw_line = ""

    def track_lines() -> Iterator[str]:
        nonlocal raw_line
        for raw_line in stream:
            yield raw_line

    reader = csv.reader(track_lines() if whitespace_as_blank else stream, strict=True)
    limit = csv.field_size_limit()
    csv.field_size_limit(max(limit, len(text)))
    line = 0
    try:
        for values in reader:
            # Parsed whitespace alone cannot distinguish a blank line from a
            # quoted value. Inspect the raw line only for single-line records.
            if (
                whitespace_as_blank
                and reader.line_num == line + 1
                and len(values) == 1
                and raw_line.isspace()
            ):
                values = []
            line = reader.line_num
            yield line, values
    except csv.Error as exc:
        problem = str(exc)
        if problem == "unexpected end of data":
            problem = "a quoted value is not closed"
        elif "expected after" in problem:
            problem = (
                "a quoted value has text after its closing quote; is a quote missing? "
                'A quote inside a quoted value is written as ""'
            )
        raise ValueError(f"{source}: line {line + 1}: {problem}") from None
    finally:
        csv.field_size_limit(limit)
