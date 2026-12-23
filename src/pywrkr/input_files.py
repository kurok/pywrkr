"""Read the files that a user names, with the same rules and messages for all.

A pipe such as ``<(cmd)`` is accepted like a regular file, text is UTF-8 with or
without a byte order mark, and every failure has a one-line message.
"""

from __future__ import annotations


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
