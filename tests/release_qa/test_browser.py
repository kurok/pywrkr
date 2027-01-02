"""Browser audit regression tests that need no browser installation."""

import pytest
from browser import REPORTS, AuditError, check_layout, check_source, check_tail, report_files


def test_report_files_requires_named_set(tmp_path):
    for group, names in REPORTS.items():
        folder = tmp_path / group
        folder.mkdir()
        for name in names:
            (folder / f"{name}.html").touch()
    assert sum(map(len, report_files(tmp_path).values())) == 99

    folder = tmp_path / "boundary-ghcr-arm64"
    (folder / "9999.html").rename(folder / "unrelated.html")
    with pytest.raises(AuditError, match="missing reports .*9999.*unexpected reports .*unrelated"):
        report_files(tmp_path)


@pytest.mark.parametrize(
    "markup",
    [
        "<!-- QA_SENTINEL -->",
        "<span>QA&#95;SENTINEL</span>",
        "<script src='https://example.com/app.js'></script>",
        "<style>@import 'https://example.com/style.css';</style>",
    ],
)
def test_source_rejects_unredacted_credential_and_external_assets(tmp_path, markup):
    report = tmp_path / "formats.html"
    report.write_text(markup, encoding="utf-8")
    with pytest.raises(AuditError, match="unsafe markup or unredacted"):
        check_source(report)


def test_secure_redaction_passes_source_audit(tmp_path):
    report = tmp_path / "formats.html"
    report.write_text("<h1>https://example.com/?token=&lt;redacted&gt;</h1>", encoding="utf-8")
    check_source(report)


@pytest.fixture
def row():
    return {
        "issues": [],
        "version": "11.2.3",
        "metadata": "GET http://example.test • 2027-01-02T21:10:20+00:00",
        "cards": ["10,000", "2s", "5000", "0 (0%)", "1ms", "2ms", "3ms", "100B"],
        "banners": [],
        "charts": 4,
        "clipping": 0,
        "stepScroll": True,
        "tail": None,
        "tailCount": 0,
        "redacted": False,
    }


@pytest.mark.parametrize(
    ("field", "value", "reason"),
    [
        ("version", "111.2.30", "report Version"),
        ("metadata", "GET http://example.test • 2027-01-01T19:00:00+00:00", "start time"),
        ("clipping", 3.8, "chart labels clipped"),
        ("stepScroll", False, "last column"),
        ("tailCount", 1, "unexpected p99.99"),
        ("banners", ["regression"], "cards or banners changed"),
    ],
)
def test_layout_rejects_geometry_content_and_freshness_regressions(row, field, value, reason):
    baseline = row["cards"], []
    expected = {
        "total_requests": 10000,
        "total_errors": 0,
        "pywrkr_version": "11.2.3",
        "started_at": "2027-01-02T21:10:20+00:00",
    }
    check_layout(row, "flow", 390, "11.2.3", expected, baseline)

    row[field] = value
    with pytest.raises(AuditError, match=reason):
        check_layout(row, "flow", 390, "11.2.3", expected, baseline)


def test_layout_requires_p99_99_on_boundary_even_if_json_and_report_omit_it(row):
    with pytest.raises(AuditError, match="p99.99 sample threshold"):
        check_layout(
            row,
            "10000",
            390,
            "11.2.3",
            {"total_requests": 10000, "total_errors": 0, "percentiles": {}},
            (row["cards"], row["banners"]),
        )


def test_tail_rejects_clipped_and_incorrect_measurements():
    tail = {"chartRight": 1, "left": 100, "right": 12, "aligned": True, "tooltip": "p99.99: 2.5 ms"}
    check_tail(tail, 0.002501)
    with pytest.raises(AuditError, match="clipped or misaligned"):
        check_tail({**tail, "right": -1}, 0.002501)
    with pytest.raises(AuditError, match="tooltip differs"):
        check_tail(tail, 0.0026)


@pytest.mark.parametrize("stem,requests", [("9999", 9999), ("prolonged-3", 10000)])
def test_missing_tail_labels_cannot_be_reported_as_passing(row, stem, requests):
    row["cards"][0] = f"{requests:,}"
    row["lastTick"] = "p99"
    expected = {"total_requests": requests, "total_errors": 0, "percentiles": {"p99": 0.03}}
    with pytest.raises(AuditError, match="expected final percentile"):
        check_layout(row, stem, 390, "11.2.3", expected, (row["cards"], []))


def test_archive_requires_complete_capture_gallery(tmp_path):
    from zipfile import ZipFile

    from browser import check_inventory

    with ZipFile(tmp_path / "incomplete.zip", "w") as archive:
        archive.writestr("QA.html", "viewer")
        archive.writestr("ghcr-amd64/flow.html", "just one report")
        with pytest.raises(AuditError, match="archive"):
            check_inventory(archive)
