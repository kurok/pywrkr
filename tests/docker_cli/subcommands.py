"""Exercise the packaged import and reporting commands against local fixtures."""

import json
from pathlib import Path
from urllib.parse import urlsplit


def _write_json(filename, payload):
    Path(filename).write_text(json.dumps(payload), encoding="utf-8")


def _read_json(filename):
    return json.loads(Path(filename).read_text(encoding="utf-8"))


async def _check_har(cli, http):
    headers = {"User-Agent": "sample-recorder", "X-Ignore": "ignore", "X-Trace": "keep"}
    entries = [
        {
            "request": {
                "url": url,
                "method": "GET",
                "headers": [{"name": key, "value": value} for key, value in headers.items()],
            },
            "response": {"status": status},
            "time": 200,
        }
        for url, status in [
            (f"{http}/orders", 201),
            (f"{http}/ui.css", 200),
            (f"{http}/orders/history", 200),
            (f"{http}/orders/skip", 200),
            (f"{http}/health", 200),
            ("http://example.invalid/orders", 200),
        ]
    ]
    _write_json("import-recording.har", {"log": {"version": "1.2", "entries": entries}})
    filters = (
        "--domain",
        urlsplit(http).netloc,
        "--include",
        "/orders",
        "--include",
        "/ui",
        "--exclude",
        "/skip",
    )
    out, _ = await cli(
        "har-import",
        "import-recording.har",
        *filters,
        "-o",
        "import-har.json",
        "--format",
        "scenario",
        "--name",
        "Recorded checkout",
        "--include-static",
        "--preserve-headers",
        "--skip-headers",
        "X-Ignore",
        "--keep-header",
        "User-Agent",
        "--think-time-multiplier",
        "3",
        "--assert-status",
    )
    assert "Wrote scenario to import-har.json" in out, out
    scenario = _read_json("import-har.json")
    assert scenario["name"] == "Recorded checkout" and scenario["base_url"] == http, scenario
    steps = scenario["steps"]
    assert [step["path"] for step in steps] == ["/orders", "/ui.css", "/orders/history"], steps
    assert [step["assert_status"] for step in steps] == [201, 200, 200], steps
    assert steps[0]["headers"] == {"User-Agent": "sample-recorder", "X-Trace": "keep"}, steps
    assert [s["think_time"] for s in steps if s.get("think_time")] == [0.6, 0.6], steps

    out, _ = await cli(
        "har-import",
        "import-recording.har",
        *filters,
        "--output",
        "import-har-no-pause.json",
        "--no-think-time",
    )
    assert "Wrote scenario to import-har-no-pause.json" in out, out
    steps = _read_json("import-har-no-pause.json")["steps"]
    assert [step["path"] for step in steps] == ["/orders", "/orders/history"], steps
    assert all("think_time" not in step for step in steps), steps

    out, _ = await cli(
        "har-import",
        "import-recording.har",
        "--format",
        "url-file",
        "--domain",
        urlsplit(http).netloc,
        "--domain",
        "example.invalid",
        "--include",
        "/orders$",
    )
    assert out.splitlines() == [f"{http}/orders", "http://example.invalid/orders"], out


async def _check_openapi(cli, http, https):
    paths = {}
    for path, method, tag, status in [
        ("/orders", "get", "public", "200"),
        ("/orders", "post", "checkout", "201"),
        ("/orders", "head", "public", "204"),
        ("/orders/internal", "get", "internal", "200"),
        ("/orders/skip", "get", "public", "200"),
        ("/health", "get", "public", "200"),
    ]:
        paths.setdefault(path, {})[method] = {
            "tags": [tag],
            "responses": {status: {"description": "Success"}},
        }
    _write_json(
        "spec.json",
        {
            "openapi": "3.0.3",
            "info": {"title": "Demo API", "version": "1"},
            "servers": [{"url": http}],
            "paths": paths,
        },
    )
    _, err = await cli("openapi-import", f"{https}/openapi.json", "--ssl-verify", code=1)
    assert "certificate" in err.lower(), err
    out, err = await cli(
        "openapi-import",
        f"{https}/openapi.json",
        "-o",
        "import-openapi.json",
        "--format",
        "scenario",
        "--name",
        "API checkout",
        "--method",
        "GET",
        "--method",
        "POST",
        "--include",
        "/orders",
        "--exclude",
        "/skip",
        "--tag",
        "public",
        "--tag-filter",
        "checkout",
        "--base-url",
        f"{http}/v2",
        "--assert-status",
        "--think-time",
        "0.25",
        "--timeout",
        "3",
        "--ssl-verify",
        "--ca-bundle",
        "server.pem",
    )
    assert "Wrote scenario to import-openapi.json (2 steps)" in out, out
    assert "certificate is not verified" not in err, err
    scenario = _read_json("import-openapi.json")
    assert scenario["name"] == "API checkout" and scenario["base_url"] == http, scenario
    assert scenario["think_time"] == 0.25, scenario
    steps = [(s["method"], s["path"], s["assert_status"]) for s in scenario["steps"]]
    assert steps == [("GET", "/v2/orders", 200), ("POST", "/v2/orders", 201)], steps

    spec_url = f"https://demo:local-only@{urlsplit(https).netloc}/openapi.json"
    _, err = await cli("openapi-import", spec_url, code=64)
    assert "refusing to send the user name and password" in err and "local-only" not in err, err
    out, err = await cli(
        "openapi-import",
        spec_url,
        "--allow-insecure-credentials",
        "--output",
        "import-openapi-urls.txt",
        "--format",
        "url-file",
        "--include",
        "^/orders$",
    )
    assert "Wrote URL file to import-openapi-urls.txt" in out, out
    assert "sent without certificate verification" in err and "local-only" not in err, err
    urls = Path("import-openapi-urls.txt").read_text(encoding="utf-8").splitlines()
    assert urls == [f"{http}/orders", f"HEAD {http}/orders"], urls


async def _check_reports(cli, http):
    baseline, current, mismatch = "sub-base.json", "sub-current.json", "sub-mismatch.json"
    await cli(f"{http}/sub-results", "-c", "1", "-t", "1", "-n", "20", "--json", baseline)
    result = _read_json(baseline)
    assert result["total_requests"] == 20 and result["total_errors"] == 0, result

    # Keep the CLI-generated schema and load shape, with deterministic gate inputs.
    result["percentiles"]["p95"] = 0.02
    result["requests_per_sec"] = 100
    _write_json(baseline, result)
    result["percentiles"]["p95"] = 0.04
    _write_json(current, result)
    result["config"]["connections"] = 2
    _write_json(mismatch, result)

    rate_rule, latency_rule = "rps < -10%", "p95 > +50%"
    out, _ = await cli(
        "compare",
        baseline,
        current,
        "--strict-config",
        "--format",
        "json",
        "--fail-on",
        rate_rule,
        "--fail-on",
        "p95 > +150%",
    )
    report = json.loads(out)
    assert report["regressed"] is False and report["exit_code"] == 0, report
    assert [rule["expression"] for rule in report["rules"]] == [rate_rule, "p95 > +150%"], report
    p95 = next(metric for metric in report["metrics"] if metric["metric"] == "p95")
    assert (p95["baseline"], p95["current"], p95["delta_pct"]) == (0.02, 0.04, 100), p95

    out, _ = await cli(
        "compare",
        baseline,
        current,
        "--format",
        "markdown",
        "--fail-on",
        latency_rule,
        code=3,
    )
    assert "regression" in out.lower() and latency_rule in out, out
    _, err = await cli("compare", baseline, mismatch, "--strict-config", code=1)
    assert "run configurations differ" in err, err

    github_output = Path("sub-github-output.txt")
    github_output.write_text("sentinel=existing\n", encoding="utf-8")
    out, _ = await cli(
        "summary",
        current,
        "--title",
        "Checkout performance",
        "--target",
        "Local checkout",
        "--marker",
        "-o",
        "sub-summary.md",
        "--github-output",
        str(github_output),
        "--threshold",
        "p95 < 60ms",
        "--th",
        "rps > 50",
        "--baseline",
        baseline,
        "--fail-on",
        rate_rule,
    )
    assert out == "", out
    markdown = Path("sub-summary.md").read_text(encoding="utf-8")
    for line in (
        "<!-- pywrkr-performance-report -->",
        "Checkout performance",
        "Local checkout",
        "✅ `p95 < 60ms`",
        "✅ `rps > 50`",
        "Compared to baseline",
        rate_rule,
    ):
        assert line in markdown, markdown
    outputs = dict(
        line.split("=", 1) for line in github_output.read_text(encoding="utf-8").splitlines()
    )
    assert outputs["sentinel"] == "existing" and outputs["passed"] == "true", outputs
    assert outputs["p95"] == "0.0400" and outputs["total_requests"] == "20", outputs

    out, _ = await cli(
        "summary",
        current,
        "--output",
        "sub-summary-breach.md",
        "--threshold",
        "p95 < 30ms",
        "--github-output",
        "sub-github-breach.txt",
        code=2,
    )
    assert out == "", out
    markdown = Path("sub-summary-breach.md").read_text(encoding="utf-8")
    assert "❌ `p95 < 30ms`" in markdown, markdown
    assert "passed=false" in Path("sub-github-breach.txt").read_text(encoding="utf-8")

    out, _ = await cli(
        "summary", current, "--baseline", baseline, "--fail-on", latency_rule, code=3
    )
    assert "performance regressed against the baseline" in out and latency_rule in out, out


async def check_subcommands(cli, http: str, https: str) -> None:
    await _check_har(cli, http)
    await _check_openapi(cli, http, https)
    await _check_reports(cli, http)
