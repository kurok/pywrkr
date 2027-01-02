"""Run a single registry/platform matrix leg. Never build or run a floating tag."""

import argparse
import json
import subprocess
from pathlib import Path

from pipeline import ARCHES, REGISTRIES, read

HERE = Path(__file__).resolve().parent


def mount(source, target, mode="ro"):
    return ["-v", f"{source.resolve()}:{target}:{mode}"]


def invoke(args, log, *, expected=0):
    result = subprocess.run(args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=480)
    log.write_bytes(result.stdout)
    if result.returncode != expected:
        print(result.stdout.decode(errors="replace")[-2400:])
        raise RuntimeError(f"{log}: exit {result.returncode}, expected {expected}")


def run_image(snapshot, root, registry, arch):
    group = f"{registry}-{arch}"
    config = read(snapshot / "snapshot.json")
    digest = config["platforms"][arch]
    image = f"{REGISTRIES[registry]}@{digest}"
    platform = f"linux/{arch}"
    subprocess.run(["docker", "pull", "--platform", platform, image], check=True, timeout=180)
    meta = json.loads(subprocess.check_output(["docker", "image", "inspect", image]))[0]
    revision = meta["Config"]["Labels"]["org.opencontainers.image.revision"]
    if (meta["Os"], meta["Architecture"], revision) != ("linux", arch, config["revision"]):
        raise ValueError(f"{image} does not match {platform} and release revision")
    docker = [
        "docker",
        "run",
        "--rm",
        "--pull=never",
        "--platform",
        platform,
        "--network",
        "none",
        "--cap-drop",
        "ALL",
        "--read-only",
        "--security-opt",
        "no-new-privileges",
        "--tmpfs",
        "/tmp:rw,nosuid,size=64m",
        "--cpus",
        "2",
        "--memory",
        "768m",
        "--pids-limit",
        "100",
    ]
    renderer = (
        subprocess.check_output(
            [
                *docker,
                "--entrypoint",
                "python",
                image,
                "-c",
                "import hashlib, pywrkr.svg_charts as s; "
                "print(hashlib.sha256(open(s.__file__, 'rb').read()).hexdigest())",
            ],
            timeout=60,
        )
        .decode()
        .strip()
    )
    if renderer != config["renderer"]:
        raise ValueError(f"{image} renderer differs from the tagged source")

    def exercise(case, name):
        print(f"{group}: {case}", flush=True)
        out = root / name
        out.mkdir(parents=True)
        # Docker runs with UID 10001. Only this fresh output directory is writable.
        out.chmod(0o777)
        invoke(
            [
                *docker,
                *mount(HERE / "cases", "/qa"),
                *mount(snapshot / "wiki", "/wiki"),
                *mount(snapshot / "docs", "/docs"),
                *mount(out, "/out", "rw"),
                "-w",
                "/out",
                "-e",
                f"QA_VERSION={config['version']}",
                "--entrypoint",
                "python",
                image,
                "-u",
                f"/qa/{case}.py",
            ],
            out / "run.log",
        )
        return out

    core = exercise("core", group)
    boundary = exercise("boundary", f"boundary-{group}")
    # Exercise the published entrypoint as well as the in-container CLI.
    cli = [
        *docker,
        *mount(core, "/core"),
        *mount(boundary, "/new"),
        *mount(HERE / "baseline-8.0.1.json", "/old.json"),
        image,
    ]
    invoke(
        [*cli, "summary", "/core/batch.json", "--threshold", "p95 < 500ms", "--title", "Batch"],
        core / "summary.md",
    )
    invoke(
        [
            *cli,
            "summary",
            "/core/candidate.json",
            "--baseline",
            "/core/control.json",
            "--fail-on",
            "p95 > +10%",
            "--title",
            "Delayed endpoint",
        ],
        core / "regression.md",
        expected=3,
    )
    for n, expected, verdict in [(10000, 0, "pass"), (9999, 3, "unknown")]:
        dest = boundary / f"upgrade-{n}.json"
        invoke(
            [
                *cli,
                "compare",
                "/old.json",
                f"/new/{n}.json",
                *(["--strict-config"] if n == 10000 else []),
                "--fail-on",
                "p99.99 > +1s",
                "--format",
                "json",
            ],
            dest,
            expected=expected,
        )
        result = read(dest)
        if result["exit_code"] != expected or result["rules"][0]["status"] != verdict:
            raise ValueError(f"Unexpected saved-baseline verdict for {n} samples")
    if group == "hub-amd64":
        for case in ("batch", "lifecycle", "advanced", "manual", "guides", "journeys"):
            exercise(case, case)
        invoke(
            [
                *docker,
                *mount(root / "journeys", "/data"),
                image,
                "summary",
                "/data/wiki-batch.json",
                "--threshold",
                "p95 < 500ms",
                "--title",
                "Wiki batch",
            ],
            root / "journeys/summary.md",
        )
    (core / "verified.json").write_text(json.dumps(digest))
    print(f"{group} passed", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("snapshot", type=Path)
    parser.add_argument("root", type=Path)
    parser.add_argument("registry", choices=REGISTRIES)
    parser.add_argument("arch", choices=ARCHES)
    run_image(**vars(parser.parse_args()))
