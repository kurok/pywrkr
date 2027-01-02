"""Resolve an immutable release snapshot and check all four Docker results."""

import argparse
import csv
import hashlib
import json
import re
import subprocess
import time
import tomllib
from datetime import datetime, timezone
from pathlib import Path

REGISTRIES = {"ghcr": "ghcr.io/kurok/pywrkr", "hub": "docker.io/ryabikov/pywrkr"}
ARCHES = ("amd64", "arm64")
DIGEST = re.compile(r"sha256:[0-9a-f]{64}")


def version_for(tag):
    if not re.fullmatch(r"v[0-9]+\.[0-9]+\.[0-9]+", tag):
        raise ValueError(f"Expected a vX.Y.Z tag, got {tag!r}")
    return tag[1:]


def platforms(index, expected):
    if not DIGEST.fullmatch(expected) or index["digest"] != expected:
        raise ValueError(f"Unexpected published index digest, expected {expected}")
    result = {}
    for arch in ARCHES:
        matches = [
            item["digest"]
            for item in index["manifests"]
            if item.get("platform", {}).get("os") == "linux"
            and item["platform"].get("architecture") == arch
        ]
        if len(matches) != 1 or not DIGEST.fullmatch(matches[0]):
            raise ValueError(f"Expected one linux/{arch} manifest")
        result[arch] = matches[0]
    return result


def inspect(image):
    # A registry may still be propagating a tag just after buildx returns.
    for attempt in range(5):
        try:
            return json.loads(
                subprocess.check_output(
                    [
                        "docker",
                        "buildx",
                        "imagetools",
                        "inspect",
                        image,
                        "--format",
                        "{{json .Manifest}}",
                    ],
                    timeout=60,
                )
            )
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
            if attempt == 4:
                raise
            time.sleep(15)


def git(*args):
    return subprocess.check_output(["git", *args])


def prepare(tag, expected, wiki, output):
    version = version_for(tag)
    ref = "refs/tags/" + tag
    revision = git("rev-parse", "--verify", ref + "^{commit}").decode().strip()
    if expected and revision != git("rev-parse", "HEAD").decode().strip():
        raise ValueError("Release tag moved since the build")
    project = tomllib.loads(git("show", f"{revision}:pyproject.toml").decode())
    if project["project"]["version"] != version:
        raise ValueError("Tag and package version differ")
    manifests = {}
    for name, repo in REGISTRIES.items():
        index = inspect(f"{repo}:{version}")
        expected = expected or index["digest"]
        manifests[name] = platforms(index, expected)
    if manifests["hub"] != manifests["ghcr"]:
        raise ValueError("Published platforms differ between registries")
    snapshot = {
        "version": version,
        "revision": revision,
        "digest": expected,
        "wiki_revision": git("-C", str(wiki), "rev-parse", "HEAD").decode().strip(),
        "date": datetime.now(timezone.utc).date().isoformat(),
        "platforms": manifests["ghcr"],
        "renderer": hashlib.sha256(git("show", f"{revision}:src/pywrkr/svg_charts.py")).hexdigest(),
    }
    # Even a manual replay uses the requested tag's manual and renderer, while
    # the harness itself is always from the workflow checkout.
    (output / "docs").mkdir(parents=True)
    (output / "docs/ci.md").write_bytes(git("show", f"{revision}:docs/ci.md"))
    (output / "wiki").mkdir()
    for page in wiki.glob("*.md"):
        if page.is_file() and not page.is_symlink():
            (output / "wiki" / page.name).write_bytes(page.read_bytes())
    (output / "snapshot.json").write_text(json.dumps(snapshot, indent=2))
    print(json.dumps(snapshot, indent=2))


def read(path):
    return json.loads(path.read_bytes())


def check_cases(path, count, suffix=""):
    cases = read(path)
    if len(cases) != count or any(c["actual" + suffix] != c["expected" + suffix] for c in cases):
        raise ValueError(f"Incomplete or failing results in {path}")
    return len(cases)


def check_supplemental(root, version):
    manual = read(root / "manual/evidence.json")
    if manual["package_version"] != version or [c["exit"] for c in manual["checks"]] != [
        2,
        2,
        0,
        0,
    ]:
        raise ValueError("Incomplete manual, API or metrics results")
    lines = (root / "advanced/evidence.jsonl").read_text().splitlines()
    results = [json.loads(line) for line in lines]
    if [(row["case"], row["exit"]) for row in results] != [
        ("distributed", 0),
        ("websocket", 0),
        ("http2-h2c", 0),
    ]:
        raise ValueError("Incomplete protocol or distributed-worker results")


def collect(snapshot, root):
    run = read(snapshot / "snapshot.json")
    check_supplemental(root, run["version"])
    run["core_cases"] = 0
    for registry in REGISTRIES:
        for arch in ARCHES:
            group = root / f"{registry}-{arch}"
            if read(group / "verified.json") != run["platforms"][arch]:
                raise ValueError(f"Unexpected image in {group}")
            run["core_cases"] += check_cases(group / "cases.json", 37)
    run["batch_cases"] = check_cases(root / "batch/cases.json", 7, "_exit") + check_cases(
        root / "lifecycle/checks.json", 10
    )
    run["journeys"] = check_cases(root / "journeys/checks.json", 11)
    guides = read(root / "guides/checks.json")
    if [c["exit"] for c in guides] != [2, 2, 0] or any(
        c["expected"] != c["actual"] for c in guides
    ):
        raise ValueError("Unexpected manual or wiki SLO verdicts")
    batch = read(root / "journeys/wiki-batch.json")
    if batch["total_errors"] or len(batch["endpoints"]) != 3:
        raise ValueError("Wiki batch must complete all three endpoints without errors")
    for i, endpoint in enumerate(batch["endpoints"], 1):
        stem = root / f"journeys/prolonged-{i}"
        rows = list(csv.reader(stem.with_suffix(".csv").read_text().splitlines()))
        if len(rows) != 101 or any(
            abs(float(rows[p][1]) - endpoint["percentiles"][f"p{p}"] * 1000) > 0.00051
            for p in [50, 75, 90, 95, 99]
        ):
            raise ValueError(f"CSV percentiles disagree with JSON for {stem}")
    (root / "run.json").write_text(json.dumps(run, indent=2))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    init = commands.add_parser("prepare")
    init.add_argument("tag")
    init.add_argument("wiki", type=Path)
    init.add_argument("output", type=Path)
    init.add_argument("--digest", default="")
    finish = commands.add_parser("collect")
    finish.add_argument("snapshot", type=Path)
    finish.add_argument("root", type=Path)
    args = parser.parse_args()
    if args.command == "prepare":
        prepare(args.tag, args.digest, args.wiki, args.output)
    else:
        collect(args.snapshot, args.root)
