import hashlib
import json
import subprocess
import sys
from pathlib import Path
from zipfile import ZipFile

import pytest

SCRIPT = Path(__file__).with_name("report.py")


def write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")


@pytest.fixture
def evidence(tmp_path):
    root = tmp_path / "input"
    write_json(
        root / "run.json",
        {
            "version": "9.1.2",
            "revision": "a" * 40,
            "wiki_revision": "b" * 40,
            "digest": "sha256:" + "c" * 64,
            "date": "2027-01-02",
            "core_cases": 4,
            "batch_cases": 2,
            "journeys": 1,
        },
    )
    for group in ("ghcr-arm64", "ghcr-amd64", "hub-arm64", "hub-amd64"):
        write_json(root / group / "cases.json", [{"case": "batch", "expected": 0, "actual": 0}])
    write_json(
        root / "batch/cases.json",
        [{"case": "slo_failure", "expected_exit": 2, "actual_exit": 2}],
    )
    write_json(
        root / "lifecycle/checks.json",
        [{"case": "reordered", "expected": 0, "actual": 0, "cmd": "private command"}],
    )
    guide_cases = [
        {
            "name": name,
            "expected": [["p99 < 1us", "FAIL"]],
            "actual": [["p99 < 1us", "FAIL"]],
            "exit": 2,
            "requests": 4201,
        }
        for name in ("manual", "wiki")
    ]
    guide_cases.append(
        {
            "name": "control",
            "expected": [["p99 < 1s", "PASS"]],
            "actual": [["p99 < 1s", "PASS"]],
            "exit": 0,
            "requests": 4201,
        }
    )
    write_json(root / "guides/checks.json", guide_cases)
    reports = ["journeys/prolonged-3.html", "ghcr-arm64/flow.html"]
    layouts = [
        {"report": report, "width": width, "label": 11, "clipping": 0}
        for report in reports
        for width in (1372, 390, 312)
    ]
    for row in layouts[:3]:
        row["p99_99"] = {
            "chartRight": 2.7,
            "left": 30.1,
            "right": 42.3,
            "aligned": True,
            "tooltip": "p99.99: 110 ms",
        }
    write_json(
        root / "audit.json",
        {
            "summary": {
                "chrome": "159.0.0.0",
                "layouts": len(layouts),
                "reports": len(reports),
                "p99_99_views": 3,
                "clipped_layouts": 0,
            },
            "layouts": layouts,
        },
    )
    for report in reports:
        path = root / report
        screens = path.parent / "screens"
        screens.mkdir(parents=True, exist_ok=True)
        path.write_text("<!DOCTYPE html><title>Fixture report</title>", encoding="utf-8")
        for width in (1372, 390):
            (screens / f"{path.stem}-{width}.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    for directory, names in (
        ("journeys", ("percentiles-1372", "percentiles-390")),
        ("ghcr-arm64", ("flow-left", "flow-right")),
    ):
        for name in names:
            (root / directory / "screens" / f"{name}.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    checks = [
        {
            "name": "wiki-batch",
            "cmd": "ignored by the publisher",
            "seconds": 90.52,
            "expected": 0,
            "actual": 0,
            "seen": {"POST /api/orders": 4201},
            "errors": 0,
        }
    ]
    write_json(root / "journeys/checks.json", checks)
    write_json(
        root / "journeys/wiki-batch.json",
        {
            "mode": "multi_url",
            "endpoint_count": 1,
            "exit_code": 0,
            "total_requests": 4201,
            "total_errors": 0,
            "config": {"connections": 50, "duration": 30.0},
            "endpoints": [
                {
                    "method": "POST",
                    "url": "http://localhost:8080/api/orders",
                    "total_requests": 4201,
                    "total_errors": 0,
                    "status_codes": {"201": 4201},
                    "percentiles": {"p95": 0.098765},
                }
            ],
        },
    )
    (root / "ghcr-arm64/run.log").write_text("private transcript", encoding="utf-8")
    (root / "ghcr-arm64/screens/unapproved.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    return root


def run_report(root, out):
    return subprocess.run(
        [sys.executable, str(SCRIPT), str(root), "9.1.2", str(out)],
        text=True,
        capture_output=True,
    )


def test_report_publishes_measured_results_and_offline_evidence(evidence, tmp_path):
    dest = tmp_path / "publication"
    result = run_report(evidence, dest)
    assert result.returncode == 0, result.stderr

    page = (dest / "QA-9.1.2.md").read_text()
    assert "| POST `/api/orders` | 4,201 | 201 | 98.77 ms | 0 |" in page
    assert "90.52 seconds" in page
    assert "6/6" in page
    assert "https://github.com/kurok/pywrkr/releases/download/v9.1.2/pywrkr-9.1.2-qa.zip" in page
    assert "assets/qa-9.1.2/percentiles-390.png" in page
    assert (dest / "assets/qa-9.1.2/percentiles-390.png").is_file()
    audit = json.loads((dest / "assets/qa-9.1.2/audit.json").read_text())
    assert audit["layouts"][0]["p99_99"]["chartRight"] == 2.7
    bundle = dest / "pywrkr-9.1.2-qa.zip"
    assert hashlib.sha256(bundle.read_bytes()).hexdigest() in page
    with ZipFile(bundle) as zip_file:
        assert zip_file.testzip() is None
        assert set(zip_file.namelist()) == {
            "QA.html",
            "audit.json",
            "run.json",
            "case-results.json",
            "journeys/checks.json",
            "journeys/wiki-batch.json",
            "journeys/prolonged-3.html",
            "journeys/screens/prolonged-3-1372.png",
            "journeys/screens/prolonged-3-390.png",
            "journeys/screens/percentiles-1372.png",
            "journeys/screens/percentiles-390.png",
            "ghcr-arm64/flow.html",
            "ghcr-arm64/screens/flow-1372.png",
            "ghcr-arm64/screens/flow-390.png",
            "ghcr-arm64/screens/flow-left.png",
            "ghcr-arm64/screens/flow-right.png",
        }
        viewer = zip_file.read("QA.html").decode()
        assert "journeys/prolonged-3.html" in viewer
        assert "ghcr-arm64/screens/flow-390.png" in viewer
        assert "Report width" in viewer
        assert b"ignored by the publisher" not in zip_file.read("journeys/checks.json")
        cases = zip_file.read("case-results.json")
        assert b"private command" not in cases
        assert json.loads(cases)["baseline"] == [
            {"name": "reordered", "expected_exit": 0, "actual_exit": 0}
        ]


def test_refuses_to_publish_failed_case_results(evidence, tmp_path):
    write_json(
        evidence / "lifecycle/checks.json", [{"case": "reordered", "expected": 0, "actual": 3}]
    )
    dest = tmp_path / "publication"
    result = run_report(evidence, dest)

    assert result.returncode != 0
    assert "reordered" in result.stderr
    assert not dest.exists()


def test_refuses_to_publish_unredacted_html(evidence, tmp_path):
    (evidence / "ghcr-arm64/flow.html").write_text(
        "<!DOCTYPE html><p>Authorization: Bearer fixture-credential</p>", encoding="utf-8"
    )
    dest = tmp_path / "publication"
    result = run_report(evidence, dest)

    assert result.returncode != 0
    assert "ghcr-arm64/flow.html" in result.stderr
    assert "fixture-credential" not in result.stderr
    assert not dest.exists()


def test_refuses_to_read_report_outside_approved_groups(evidence, tmp_path):
    path = evidence / "audit.json"
    audit = json.loads(path.read_text())
    audit["layouts"][0]["report"] = "../other.html"
    write_json(path, audit)
    dest = tmp_path / "publication"
    result = run_report(evidence, dest)

    assert result.returncode != 0
    assert "Unapproved report path" in result.stderr
    assert not dest.exists()
