"""Package audited release QA evidence for the public wiki and GitHub release."""

import argparse
import hashlib
import json
import math
import re
import tempfile
from datetime import date
from html import escape, unescape
from pathlib import Path, PurePosixPath
from urllib.parse import urlsplit
from zipfile import ZIP_DEFLATED, ZipFile

REPO = "https://github.com/kurok/pywrkr"
WIKI_ASSETS = "https://raw.githubusercontent.com/wiki/kurok/pywrkr"
GROUPS = ("ghcr-arm64", "ghcr-amd64", "hub-arm64", "hub-amd64")
BOUNDARIES = tuple(f"boundary-{group}" for group in GROUPS)
REPORT_GROUPS = (*GROUPS, *BOUNDARIES, "journeys")
WIKI_CAPTURES = {
    "percentiles-390.png": "journeys/screens/percentiles-390.png",
    "percentiles-1372.png": "journeys/screens/percentiles-1372.png",
    "orders.png": "journeys/screens/prolonged-3-1372.png",
    "steps-left.png": "ghcr-arm64/screens/flow-left.png",
    "steps-right.png": "ghcr-arm64/screens/flow-right.png",
}
SENSITIVE = re.compile(
    r"/(?:Users|home|private)/|/github/workspace/|QA_SENTINEL|"
    r"\b(?:github_pat_|gh[pousr]_)[a-z0-9_]+|"
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----|\bBearer\s+(?!<redacted>)[^\s<>]+|"
    r"https?://[^/\s<>]+:[^/\s<>]+@|"
    r"[?&](?:token|api[_-]?key|password|secret)=(?!<redacted>)[^\s<>&]+",
    re.IGNORECASE,
)
VERSION = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+(?:[-.][a-zA-Z0-9]+)*")
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


def read_evidence(root, name):
    path = root / name
    if path.resolve() != path or not path.is_file():
        raise ValueError(f"Missing or unsafe evidence file: {name}")
    return path.read_bytes()


def json_evidence(root, name):
    return json.loads(read_evidence(root, name))


def json_bytes(value):
    return (json.dumps(value, indent=2, allow_nan=False) + "\n").encode()


def checked_text(name, data):
    if SENSITIVE.search(unescape(data.decode())):
        raise ValueError(f"Sensitive content in evidence file: {name}")
    return data


def count(value):
    if type(value) is not int or value < 0:
        raise ValueError("Evidence counts must be nonnegative integers")
    return value


def measurement(value):
    result = float(value)
    if not math.isfinite(result) or result < 0:
        raise ValueError("Duration and latency measurements must be finite and nonnegative")
    return result


def run_metadata(root, version):
    data = json_evidence(root, "run.json")
    if data["version"] != version or not VERSION.fullmatch(version):
        raise ValueError("Release version does not match run metadata")
    for field in ("revision", "wiki_revision"):
        if not re.fullmatch(r"[a-f0-9]{7,64}", data[field]):
            raise ValueError(f"Invalid {field} in run metadata")
    if not re.fullmatch(r"sha256:[a-f0-9]{64}", data["digest"]):
        raise ValueError("Invalid image index digest in run metadata")
    return {
        "version": version,
        "revision": data["revision"],
        "wiki_revision": data["wiki_revision"],
        "digest": data["digest"],
        "date": date.fromisoformat(data["date"]).isoformat(),
        **{key: count(data[key]) for key in ("core_cases", "batch_cases", "journeys")},
    }


def chrome_audit(root):
    data = json_evidence(root, "audit.json")
    summary = data["summary"]
    rows = []
    reports = {}
    for row in data["layouts"]:
        name = row["report"]
        group, _, report = name.partition("/")
        if group not in REPORT_GROUPS or not re.fullmatch(r"[a-z0-9-]+\.html", report):
            raise ValueError("Unapproved report path in Chrome audit")
        width = count(row["width"])
        if width == 0 or width in reports.setdefault(name, set()):
            raise ValueError(f"Invalid or repeated viewport for {name}")
        reports[name].add(width)
        rows.append(
            {
                "report": name,
                "width": width,
                "label": measurement(row["label"]),
                "clipping": count(row["clipping"]),
            }
        )
        if tail := row.get("p99_99"):
            if tail["aligned"] is not True or not re.fullmatch(
                r"p99\.99: [0-9,.]+ ms", tail["tooltip"]
            ):
                raise ValueError(f"Unexpected p99.99 measurements for {name}")
            rows[-1]["p99_99"] = {
                **{key: measurement(tail[key]) for key in ("chartRight", "left", "right")},
                "aligned": True,
                "tooltip": tail["tooltip"],
            }
    if (
        not reports
        or count(summary["layouts"]) != len(rows)
        or count(summary["reports"]) != len(reports)
        or count(summary["p99_99_views"]) > len(rows)
        or summary["clipped_layouts"] != 0
        or any(row["clipping"] for row in rows)
        or not re.fullmatch(r"[0-9]+(?:\.[0-9]+){1,3}", summary["chrome"])
    ):
        raise ValueError("Incomplete or failing Chrome audit")
    summary = {
        key: summary[key]
        for key in ("chrome", "layouts", "reports", "p99_99_views", "clipped_layouts")
    }
    for key in ("min_visible", "min_height"):
        if key in data["summary"]:
            summary[key] = measurement(data["summary"][key])
    return {"summary": summary, "layouts": rows}, reports


def case_results(root, run):
    sources = {
        **{group: (f"{group}/cases.json", "expected", "actual") for group in GROUPS},
        "batch": ("batch/cases.json", "expected_exit", "actual_exit"),
        "baseline": ("lifecycle/checks.json", "expected", "actual"),
    }
    cases = {}
    for group, (path, expected_key, actual_key) in sources.items():
        cases[group] = []
        for row in json_evidence(root, path):
            name = row["case"]
            if not re.fullmatch(r"[a-z][a-z0-9_-]+", name):
                raise ValueError("Unapproved release QA case name")
            expected, actual = count(row[expected_key]), count(row[actual_key])
            if actual != expected:
                raise ValueError(f"QA case failed in {group}: {name}")
            cases[group].append({"name": name, "expected_exit": expected, "actual_exit": actual})
    if (
        sum(len(cases[group]) for group in GROUPS) != run["core_cases"]
        or len(cases["batch"]) + len(cases["baseline"]) != run["batch_cases"]
    ):
        raise ValueError("Case counts differ from run metadata")

    guides = json_evidence(root, "guides/checks.json")
    if {row["name"]: count(row["exit"]) for row in guides} != {
        "manual": 2,
        "wiki": 2,
        "control": 0,
    }:
        raise ValueError("Unexpected manual and wiki CI guide exit codes")
    cases["guides"] = []
    for row in guides:
        if row["actual"] != row["expected"]:
            raise ValueError(f"Unexpected threshold verdicts for {row['name']}")
        if any(
            not re.fullmatch(r"[a-z0-9_.]+ [<>] [0-9.]+(?:ns|us|ms|s|%)?", rule)
            or verdict not in {"PASS", "FAIL"}
            for rule, verdict in row["actual"]
        ):
            raise ValueError("Unapproved CI guide output")
        cases["guides"].append(
            {
                "name": row["name"],
                "exit": row["exit"],
                "requests": count(row["requests"]),
                "verdicts": row["actual"],
            }
        )
    return cases


def batch_evidence(root):
    checks = json_evidence(root, "journeys/checks.json")
    journeys = []
    for check in checks:
        if not re.fullmatch(r"[a-z][a-z0-9-]+", check["name"]):
            raise ValueError("Unapproved journey name")
        expected, actual = count(check["expected"]), count(check["actual"])
        if expected != actual:
            raise ValueError(f"Journey failed: {check['name']}")
        journeys.append(
            {
                "name": check["name"],
                "seconds": measurement(check["seconds"]),
                "expected": expected,
                "actual": actual,
            }
        )
    batch_checks = [check for check in checks if check["name"] == "wiki-batch"]
    if len(batch_checks) != 1:
        raise ValueError("Expected one recorded wiki batch")
    check = batch_checks[0]
    data = json_evidence(root, "journeys/wiki-batch.json")
    endpoints = []
    for endpoint in data["endpoints"]:
        url = urlsplit(endpoint["url"])
        method = endpoint["method"]
        path = url.path or "/"
        if (
            url.scheme != "http"
            or url.hostname not in {"localhost", "127.0.0.1", "::1"}
            or url.username is not None
            or url.password is not None
            or url.query
            or url.fragment
            or not re.fullmatch(r"/[a-zA-Z0-9/_-]*", path)
            or not re.fullmatch(r"[A-Z]+", method)
        ):
            raise ValueError("Batch endpoint must be an approved local fixture")
        if any(not re.fullmatch(r"[1-5][0-9]{2}", code) for code in endpoint["status_codes"]):
            raise ValueError("Invalid HTTP status code in batch evidence")
        statuses = {code: count(hits) for code, hits in sorted(endpoint["status_codes"].items())}
        requests = count(endpoint["total_requests"])
        errors = count(endpoint["total_errors"])
        if check["seen"].get(f"{method} {path}") != requests:
            raise ValueError(f"Fixture request count differs for {method} {path}")
        endpoints.append(
            {
                "method": method,
                "path": path,
                "total_requests": requests,
                "total_errors": errors,
                "status_codes": statuses,
                "p95_ms": measurement(endpoint["percentiles"]["p95"]) * 1000,
            }
        )
    if (
        not endpoints
        or data["endpoint_count"] != len(endpoints)
        or data["exit_code"] != 0
        or count(data["total_requests"]) != sum(row["total_requests"] for row in endpoints)
        or data["total_errors"] != sum(row["total_errors"] for row in endpoints)
    ):
        raise ValueError("Incomplete or failing wiki batch evidence")
    return {
        "connections": count(data["config"]["connections"]),
        "duration": measurement(data["config"]["duration"]),
        "seconds": measurement(check["seconds"]),
        "total_requests": data["total_requests"],
        "total_errors": data["total_errors"],
        "endpoints": endpoints,
    }, journeys


def archive_files(root, reports):
    files = {}
    previews = {}
    captures = set(WIKI_CAPTURES.values())
    extra_captures = {
        **{group: ("flow-left", "flow-right", "formats-left", "formats-right") for group in GROUPS},
        **{group: ("percentiles-390", "percentiles-1372") for group in BOUNDARIES},
    }
    for group, stems in extra_captures.items():
        captures.update(
            f"{group}/screens/{stem}.png"
            for stem in stems
            if (root / group / "screens" / f"{stem}.png").exists()
        )

    for report, widths in sorted(reports.items()):
        files[report] = checked_text(report, read_evidence(root, report))
        path = PurePosixPath(report)
        previews[report] = {}
        for width in sorted(widths, reverse=True):
            screenshot = (path.parent / "screens" / f"{path.stem}-{width}.png").as_posix()
            if width in (390, 1372) or (root / screenshot).exists():
                captures.add(screenshot)
                previews[report][width] = screenshot

    for capture in sorted(captures):
        data = read_evidence(root, capture)
        if not data.startswith(PNG_SIGNATURE):
            raise ValueError(f"Invalid PNG capture: {capture}")
        files[capture] = data
    return files, previews


def viewer_html(version, audit, previews, captures):
    """Make a local viewer that embeds the original report at each audited width."""
    options = "\n".join(f'<option value="{name}">{name}</option>' for name in previews)
    widths = sorted({row["width"] for row in audit["layouts"]}, reverse=True)
    width_options = "\n".join(f'<option value="{width}">{width} px</option>' for width in widths)
    width_index = {
        name: [row["width"] for row in audit["layouts"] if row["report"] == name]
        for name in previews
    }
    gallery = "\n".join(f'<li><a href="{name}">{escape(name)}</a></li>' for name in captures)
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>pywrkr {version} QA evidence</title>
<style>
  :root {{ color-scheme: dark; font: 16px/1.55 system-ui, sans-serif; }}
  body {{ margin: 0; background: #121826; color: #e6edf7; }}
  main {{ max-width: 88rem; padding: clamp(1rem, 4vw, 3rem); margin: auto; }}
  h1, h2 {{ line-height: 1.2; }}
  a {{ color: #a5d7ff; }}
  p {{ margin-block: .8rem 1.2rem; }}
  .panel {{ background: #1c2638; padding: 1.25rem; border-radius: .8rem; }}
  .controls {{ display: flex; flex-wrap: wrap; gap: .75rem 1.5rem; }}
  label {{ display: grid; grid-template-columns: minmax(0, 1fr); gap: .25rem; min-width: 0; }}
  select {{ box-sizing: border-box; padding: .6rem; font: inherit; max-width: 100%; }}
  #viewport {{ overflow: auto; border: 1px solid #495569; }}
  iframe {{ display: block; height: 40rem; border: 0; background: white; }}
  ul {{ padding-left: 1.4rem; }}
  li {{ overflow-wrap: anywhere; }}
</style>
</head>
<body>
<main>
<h1>pywrkr {version} QA evidence</h1>
<p>{audit["summary"]["reports"]} reports across {audit["summary"]["layouts"]} Chrome layouts.
Select a report and viewport to inspect the original HTML. Scroll the preview to see its edges.</p>
<section class="panel" aria-label="Report viewer">
  <div class="controls">
    <label>HTML report <select id="report">{options}</select></label>
    <label>Report width <select id="width">{width_options}</select></label>
  </div>
  <p><a id="original">Open the original report</a>
     <span id="capture-link"> · <a id="capture">Open the Chrome capture</a></span></p>
  <div id="viewport"><iframe id="preview" title="Original pywrkr report"
      sandbox="allow-scripts"></iframe></div>
</section>
<p><a href="audit.json">Chrome measurements</a> ·
<a href="case-results.json">Case results</a> ·
<a href="journeys/wiki-batch.json">Batch results</a> ·
<a href="journeys/checks.json">Journey results</a> ·
<a href="run.json">Run metadata</a></p>
<details><summary>All Chrome captures</summary><ul>{gallery}</ul></details>
</main>
<script>
  const captures = {json.dumps(previews)};
  const widths = {json.dumps(width_index)};
  const report = document.getElementById('report');
  const width = document.getElementById('width');
  const frame = document.getElementById('preview');
  function update() {{
    for (const option of width.options) {{
      option.disabled = !widths[report.value].includes(Number(option.value));
    }}
    if (width.selectedOptions[0].disabled) {{
      width.selectedIndex = Array.from(width.options).findIndex(option => !option.disabled);
    }}
    if (frame.getAttribute('src') !== report.value) frame.src = report.value;
    frame.width = width.value;
    document.getElementById('original').href = report.value;
    const screenshot = captures[report.value][width.value];
    document.getElementById('capture-link').hidden = !screenshot;
    if (screenshot) document.getElementById('capture').href = screenshot;
  }}
  report.addEventListener('change', update);
  width.addEventListener('change', update);
  update();
</script>
</body>
</html>
"""


def wiki_markdown(run, audit, batch, bundle, capture_count):
    version = run["version"]
    summary = audit["summary"]
    widths = sorted({row["width"] for row in audit["layouts"]}, reverse=True)
    viewport_list = ", ".join(f"{width:,}" for width in widths)
    assets = f"{WIKI_ASSETS}/assets/qa-{version}"
    tagged_source = f"{REPO}/blob/v{version}"
    release = f"{REPO}/releases"
    release_asset = f"{release}/download/v{version}/{bundle.name}"
    archive_hash = hashlib.sha256(bundle.read_bytes()).hexdigest()
    rows = []
    for endpoint in batch["endpoints"]:
        codes = ", ".join(endpoint["status_codes"]) or "—"
        rows.append(
            f"| {endpoint['method']} `{endpoint['path']}` | {endpoint['total_requests']:,} | "
            f"{codes} | {endpoint['p95_ms']:.2f} ms | {endpoint['total_errors']:,} |"
        )
    batch_rows = "\n".join(rows)
    summary_rows = "\n".join(
        [
            f"| Published container images | **{run['core_cases']:,}/{run['core_cases']:,}**"
            " core cases passed |",
            f"| Chrome report layouts | **{summary['layouts']:,}/{summary['layouts']:,}**"
            f" passed across {summary['reports']:,} HTML reports |",
            f"| Multiple-URL batch | **{batch['total_requests']:,} requests**,"
            f" {batch['total_errors']:,} errors, {batch['seconds']:.2f} seconds |",
            f"| Additional workflows | **{run['batch_cases']:,}/{run['batch_cases']:,}**"
            f" batch and baseline cases and **{run['journeys']:,}/{run['journeys']:,}**"
            " user journeys passed |",
        ]
    )
    batch_command = (
        f"pywrkr --url-file urls.txt -c {batch['connections']} -d {batch['duration']:g} "
        "--html-report prolonged.html -e prolonged.csv --json wiki-batch.json"
    )
    steps_left = f"![Scenario step names, request counts and errors]({assets}/steps-left.png)"
    steps_right = f"![Scenario p95, p99 and maximum response times]({assets}/steps-right.png)"
    date_run = date.fromisoformat(run["date"])
    run_date = f"{date_run.day} {date_run:%B %Y}"
    return f"""# pywrkr {version} QA report

**{run_date} · [Release {version}]({release}/tag/v{version})**

| Check | Result |
| --- | --- |
{summary_rows}

[Download the interactive QA report and {capture_count:,} Chrome screenshots]({release_asset}).
Extract the ZIP and open **QA.html**. Choose an HTML report and viewport width to explore it.

## HTML reports in Chrome

Chrome displayed the full `p99.99` label in **{summary["p99_99_views"]:,}** views. Each image
variant was checked just below and above the tail-percentile boundary. At 9,999 samples, the chart
ended at `p99.9`. At 10,000 and 10,001 samples, it included `p99.99`.

### Orders latency at 390 CSS pixels

![The complete p99.99 label on the mobile orders chart]({assets}/percentiles-390.png)

### Orders latency at 1,372 CSS pixels

![The orders response-time percentile chart in desktop Chrome]({assets}/percentiles-1372.png)

[Chrome layout measurements]({assets}/audit.json) ·
[HTML output guide]({tagged_source}/docs/output.md)

## Multiple-URL batch

The [multiple-URL wiki example]({REPO}/wiki/Testing-Multiple-URLs) ran against a local HTTP
fixture in file order, with {batch["connections"]} connections for {batch["duration"]:g} seconds
per endpoint. The run generated a combined JSON export and individual HTML and CSV reports.

```sh
{batch_command}
```

| Endpoint | Requests | HTTP status | p95 | Errors |
| --- | ---: | ---: | ---: | ---: |
{batch_rows}

The fixture counted the requests independently and agreed with the batch results.

![The complete orders HTML report in Chrome]({assets}/orders.png)

## Scenarios and failure handling

Scenario checks covered cookies, CSV users, token extraction, request bodies from files, custom
headers and rate limits. At 390 CSS pixels, the step table scrolled independently so both the
step names and the final latency columns remained accessible.

| Start of the step table | After scrolling to the right |
| --- | --- |
| {steps_left} | {steps_right} |

The CI examples from the [manual]({tagged_source}/docs/ci.md) and
[wiki]({REPO}/wiki/SLO-Thresholds-for-CI) exercised both threshold outcomes. The example
workload hit the intentional threshold failure and exited with code 2. The control passed with
exit code 0.

The suite also covered baseline comparison and retention, HAR and OpenAPI imports, HTTP/2 over
cleartext, WebSocket echo, distributed workers, Python APIs and a local Prometheus receiver.
Expected failures covered invalid options, connection refusal, interruptions and output errors.

## Environment and scope

- **Images** · `ghcr.io/kurok/pywrkr:{version}` and `docker.io/ryabikov/pywrkr:{version}`
  shared the index digest `{run["digest"]}`. Both registries were tested on Linux AMD64 and ARM64.
- **Fixtures** · The suite used local fixture services. Timings describe this test run.
- **Browser** · Chrome {summary["chrome"]} ran offline with viewports of {viewport_list}
  CSS pixels. Desktop Chrome simulated the narrower widths.
- **References** · [Tagged manual]({tagged_source}/docs/README.md) ·
  [Source revision]({REPO}/commit/{run["revision"]}) · Wiki revision `{run["wiki_revision"]}`.
- **Evidence ZIP SHA-256** · `{archive_hash}`
"""


def publish(root, version, dest):
    if dest.exists() or dest.is_symlink():
        raise ValueError("The publication destination must be new")
    run = run_metadata(root, version)
    audit, reports = chrome_audit(root)
    batch, journeys = batch_evidence(root)
    if len(journeys) != run["journeys"]:
        raise ValueError("Journey count differs from run metadata")
    cases = case_results(root, run)
    files, previews = archive_files(root, reports)
    captures = sorted(name for name in files if name.endswith(".png"))
    files["QA.html"] = viewer_html(version, audit, previews, captures).encode()
    files["audit.json"] = json_bytes(audit)
    files["run.json"] = json_bytes(run)
    files["case-results.json"] = json_bytes(cases)
    files["journeys/wiki-batch.json"] = json_bytes(batch)
    files["journeys/checks.json"] = json_bytes(journeys)

    dest.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=dest.parent) as temp:
        prepared = Path(temp) / "publication"
        assets = prepared / "assets" / f"qa-{version}"
        assets.mkdir(parents=True)
        bundle = prepared / f"pywrkr-{version}-qa.zip"
        with ZipFile(bundle, "w", ZIP_DEFLATED, compresslevel=6) as archive:
            for name, data in sorted(files.items()):
                archive.writestr(name, data)
        for filename, source in WIKI_CAPTURES.items():
            (assets / filename).write_bytes(files[source])
        (assets / "audit.json").write_bytes(files["audit.json"])
        (prepared / f"QA-{version}.md").write_text(
            wiki_markdown(run, audit, batch, bundle, len(captures)), encoding="utf-8"
        )
        prepared.rename(dest)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output_root", type=Path)
    parser.add_argument("version")
    parser.add_argument("dest", type=Path)
    args = parser.parse_args()
    try:
        publish(args.output_root.resolve(), args.version, args.dest.absolute())
    except (ValueError, KeyError, TypeError, OSError) as exc:
        parser.exit(1, f"Release QA publication failed: {exc}\n")


if __name__ == "__main__":
    main()
