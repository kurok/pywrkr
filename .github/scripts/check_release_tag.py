#!/usr/bin/env python3
"""Check that a release tag names the version of the package it points to.

Usage: check_release_tag.py TAG

Run from the repository root. Three workflows start on a version tag without
waiting for each other: the GitHub release, PyPI and the container images. Each
runs this first, so a wrong tag publishes nothing (#684). Exits 1 unless TAG is
``v`` followed by the version in pyproject.toml. An alias such as ``v2`` is not a
release, whatever version it points to.
"""

from __future__ import annotations

import sys
import tomllib
from pathlib import Path


def main(argv: list[str]) -> int:
    (tag,) = argv
    version = tomllib.loads(Path("pyproject.toml").read_text(encoding="utf-8"))["project"][
        "version"
    ]
    if tag != f"v{version}":
        print(
            f"::error::Tag {tag} does not match the version in pyproject.toml ({version}). "
            f"Nothing is published. The tag of this version is v{version}."
        )
        return 1
    print(f"Tag {tag} matches the version in pyproject.toml.")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
