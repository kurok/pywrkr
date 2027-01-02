"""Verify the Docker artifacts independently of pywrkr. Standard library only."""

import csv
import html
import json
import re
from pathlib import Path
from urllib.parse import urlsplit


def cards(path: Path) -> list[str]:
    return re.findall(r'<div class="value[^"]*">([^<]*)</div>', path.read_text())


def compare_html(path: Path, entry: dict) -> None:
    card = cards(path)
    assert len(card) == 8, path
    assert int(card[0].replace(",", "")) == entry["total_requests"], path
    assert int(card[3].split()[0].replace(",", "")) == entry["total_errors"], path
    if entry["total_requests"] == entry["total_errors"]:
        assert card[4:7] == ["n/a"] * 3
    else:
        for i, key in [(5, "p95"), (6, "p99")]:
            value = entry["percentiles"][key]
            unit = "ms" if value >= 0.001 else "us"
            assert card[i] == f"{value * (1000 if unit == 'ms' else 1000000):.2f}{unit}", (
                path,
                card[i],
                value,
            )


def compare_csv(path: Path, entry: dict) -> None:
    rows = list(csv.reader(path.read_text().splitlines()))
    assert rows[0] == ["Percentage", "Time (ms)"]
    assert [int(a) for a, b in rows[1:]] == list(range(1, 101))
    values = [float(b) for a, b in rows[1:]]
    assert sorted(values) == values
    for p in (50, 75, 90, 95, 99):
        assert abs(values[p - 1] - entry["percentiles"]["p" + str(p)] * 1000) < 0.00051


def verify(r: Path) -> None:
    def read(n):
        return (r / n).read_text()

    def j(n):
        return json.loads(read(n + ".json"))

    cases = j("cases")
    seen = {c["case"]: c["server"] for c in cases}
    assert len(seen) == len(cases) == 37
    for c in cases:
        assert c["expected"] == c["actual"] and not any(c["workers"]), c
        assert "Traceback (most recent call last)" not in read(c["case"] + ".log"), c
        if c["expected"] == 64:
            assert not c["server"], c
    assert seen["batch"] == {"GET /": 36, "GET /api/users": 36, "POST /api/orders": 36}
    assert seen["exact"] == {"GET /": 1000} and j("exact")["total_requests"] == 1000
    assert seen["post"] == {"POST /api/data": 12} and "100.00% (12/12)" in read("post.log")
    assert "10.0s duration" in read("first.log") and f"{seen['first']['GET /']:,}" in read(
        "first.log"
    )

    for name, case, codes, prefix in [
        ("batch", "batch", [0, 0, 0], "endpoint"),
        ("after", "regression", [0, 3, 0], None),
        ("threshold", "threshold", [0, 2, 0], "slo"),
        ("mixed", "mixed", [0, 1, 0], "mixed"),
        ("replay", "replay", [0, 0], None),
    ]:
        result = j(name)
        e = result["endpoints"]
        assert (
            result["endpoint_count"] == len(codes)
            and [x["exit_code"] for x in e] == codes
            and result["exit_code"] == max(codes)
        )
        assert (
            result["total_requests"]
            == sum(seen[case].values())
            == sum(x["total_requests"] for x in e)
        )
        assert result["total_errors"] == sum(x["total_errors"] for x in e)
        assert [x["method"] + " " + urlsplit(x["url"]).path for x in e] == list(seen[case])
        for i, x in enumerate(e, 1):
            if prefix:
                compare_html(r / f"{prefix}-{i}.html", x)
            if name == "batch":
                compare_csv(r / f"endpoint-{i}.csv", x)
    assert j("batch")["endpoints"][2]["status_codes"] == {"201": 36}
    assert j("mixed")["endpoints"][1]["status_codes"] == {"503": 12}
    assert not any(
        (r / f).exists()
        for f in ["reject.json", "unwritten.json", "clash-2.html", "endpoint.html", "endpoint.csv"]
    )
    assert j("threshold-base") == j("threshold") and j("batch") == j("before")
    assert len(list(r.glob("retained-*.html"))) == 3 and "cannot write JSON" in read(
        "write-error.log"
    )
    for name in [
        "formats",
        "partial",
        "refused",
        "interrupted",
        "flow",
        "profile",
        "ws",
        "distributed",
    ]:
        compare_html(r / f"{name}.html", j(name))
    assert len(list(r.glob("*.html"))) == 21
    for p in r.glob("*.html"):
        body = p.read_text()
        assert len(cards(p)) == 8 and body.count("<svg ") >= 4
        assert not re.search(
            r"<script|<link |<img |@import|QA_SENTINEL|NaN|Infinity", body, re.I
        ), p
    compare_csv(r / "formats.csv", j("formats"))
    f = j("formats")
    assert (
        f["rate_verdict"]["passed"]
        and f["total_bytes"] == 3072 * f["total_requests"] > f["total_wire_bytes"]
    )
    assert "QA_SENTINEL" not in read("formats.log") + read(
        "formats.json"
    ) and "<redacted>" in html.unescape(read("formats.html"))
    assert "<table " in read("formats.log") and "ttfb" in f["latency_breakdown"]
    assert j("partial")["status_codes"] == {"200": 60, "503": 20} and "HTTP 503" in read(
        "partial.html"
    )
    assert j("interrupted")["interrupted"] and "Interrupted: partial" in read("interrupted.html")
    assert (
        j("flow")["total_errors"] == j("flow")["extract_failures"] == 0
        and j("flow")["thresholds"][0]["passed"]
    )
    assert j("flow")["step_stats"]["get-profile"]["count"] == seen["scenario"]["GET /me"] > 0
    assert (
        seen["data"] == {"POST /auth/login": 2, "login alice": 1, "login bob": 1}
        and not j("data")["total_errors"]
    )
    assert j("users")["total_requests"] == seen["users"]["GET /"] > 5
    assert j("slow")["rate_verdict"]["floor_failed"]
    assert all(
        abs(x - y) <= 2 for x, y in zip(j("profile")["rps_per_second"], [10, 30, 60], strict=True)
    )
    ws = j("ws")["websocket"]
    assert (
        ws["connections"]["opened"] == 5
        and ws["messages"]["received"] == ws["messages"]["sent"] == seen["ws"]["echo"] > 0
    )
    assert (
        j("distributed")["total_requests"] == seen["distributed"]["GET /"] == 1000
        and j("distributed")["connections"] == 20
    )
    assert j("capacity")["max_sustainable_users"] == 2
    assert "pywrkr_requests_total 12" in read("push.txt") and "Metrics export failed" in read(
        "export.html"
    )
    assert seen["python"] == {"GET /health": 24} and set(seen["api-run"]) == {"GET /api/users"}
    assert len(j("api-flow")["steps"]) == 1 and j("recorded")["steps"][0]["think_time"] == 0.98
    assert (
        set(seen["har-run"]) == {"GET /", "GET /api/users"} and j("replay")["total_requests"] == 20
    )
    assert j("candidate")["percentiles"]["p95"] > j("control")["percentiles"][
        "p95"
    ] * 1.1 and "REGRESSION: 1 of 1" in read("compare.log")
    print(
        "PASS • 37 cases, server counts, exit codes, baseline behavior, "
        "imports, reports and CSV percentiles"
    )
