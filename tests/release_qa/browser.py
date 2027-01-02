"""Audit the release QA HTML reports offline in installed Google Chrome."""

from __future__ import annotations

import argparse
import html
import json
import math
import re
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING, Any
from zipfile import ZipFile

if TYPE_CHECKING:
    from playwright.sync_api import Page

WIDTHS = (1372, 1024, 769, 390, 312)
SCREEN_WIDTHS = (1372, 390)
PLATFORMS = ("ghcr-arm64", "ghcr-amd64", "hub-amd64", "hub-arm64")
BATCH_REPORTS = {"endpoint": "batch", "mixed": "mixed", "slo": "threshold"}
CORE_REPORTS = (
    "distributed",
    "export",
    "flow",
    "formats",
    "interrupted",
    "partial",
    "profile",
    "refused",
    "ws",
)
CORE_NAMES = {
    *CORE_REPORTS,
    *(f"{prefix}-{index}" for prefix in (*BATCH_REPORTS, "retained") for index in range(1, 4)),
}
REPORTS = {
    **dict.fromkeys(PLATFORMS, CORE_NAMES),
    "journeys": {"prolonged-1", "prolonged-2", "prolonged-3"},
    **dict.fromkeys((f"boundary-{platform}" for platform in PLATFORMS), {"9999", "10000", "10001"}),
}
PERCENTILE_SELECTOR = 'svg[aria-label="Response Time (ms)"]'
UNSAFE_HTML = re.compile(r"<\s*(?:script|link|img)\b|@import\b|QA_SENTINEL", re.IGNORECASE)

MEASURE = r"""(percentileSelector) => {
    const all = (selector) => [...document.querySelectorAll(selector)];
    const text = (selector) => all(selector).map((element) => element.innerText.trim());
    const svgs = all('svg');
    const labels = all('svg text');
    const issues = [];
    const clipped = [];
    const minLabel = labels.length
        ? Math.min(...labels.map((label) => label.getBoundingClientRect().height)) : 0;
    const pageOverflow = document.documentElement.scrollWidth - innerWidth;

    if (pageOverflow > 0) issues.push('page overflow');
    if (minLabel < 10) issues.push('missing or tiny chart labels');
    if (svgs.some((svg) => !svg.clientWidth || !svg.clientHeight)) {
        issues.push('invisible chart');
    }
    if (/\b(?:NaN|Infinity|undefined|QA_SENTINEL)\b/i.test(document.body.innerText)) {
        issues.push('invalid or unredacted report content');
    }

    let stepScroll = false;
    for (const panel of all('.table-scroll, .chart-scroll')) {
        const scrollWidth = panel.scrollWidth;
        if (scrollWidth <= panel.clientWidth) continue;
        const name = panel.closest('.chart-card')?.querySelector('h3')?.textContent.trim();
        panel.scrollLeft = scrollWidth;
        if (panel.scrollLeft + panel.clientWidth < scrollWidth - 1
            || !['auto', 'scroll'].includes(getComputedStyle(panel).overflowX)) {
            issues.push('horizontal scrolling cannot reach the end of ' + name);
        }
        if (name === 'Per-Step Breakdown' && panel.scrollLeft > 0) {
            const lastCell = panel.querySelector('thead tr > :last-child')
                ?? panel.querySelector('tr > :last-child');
            const right = panel.getBoundingClientRect().left + panel.clientWidth;
            stepScroll = !!lastCell && lastCell.getBoundingClientRect().right <= right + 1;
        }
        panel.scrollLeft = 0;
    }

    for (const svg of svgs) {
        const bounds = svg.getBoundingClientRect();
        const parts = [...svg.querySelectorAll('text')];
        for (const [index, label] of parts.entries()) {
            const box = label.getBoundingClientRect();
            const outside = Math.max(
                bounds.left - box.left, box.right - bounds.right,
                bounds.top - box.top, box.bottom - bounds.bottom,
            );
            if (outside > 0.1) clipped.push(outside);
            for (const next of parts.slice(index + 1)) {
                const other = next.getBoundingClientRect();
                const overlapX = Math.min(box.right, other.right) - Math.max(box.left, other.left);
                const overlapY = Math.min(box.bottom, other.bottom) - Math.max(box.top, other.top);
                if (overlapX > 1 && overlapY > 1) {
                    issues.push('overlapping labels in ' + svg.ariaLabel);
                }
            }
        }
    }

    const percentiles = document.querySelector(percentileSelector);
    const ticks = labels.filter((label) => label.textContent.trim() === 'p99.99');
    let tail = null;
    if (ticks.length === 1 && ticks[0].ownerSVGElement === percentiles) {
        const tick = ticks[0];
        const panel = percentiles.parentElement;
        const x = tick.x.baseVal.getItem(0).value;
        const point = [...percentiles.querySelectorAll('.pt')].at(-1);
        panel.scrollLeft = panel.scrollWidth;
        const box = tick.getBoundingClientRect();
        const region = panel.getBoundingClientRect();
        tail = {
            chartRight: percentiles.getBoundingClientRect().right - box.right,
            left: box.left - region.left,
            right: region.left + panel.clientWidth - box.right,
            aligned: point?.cx.baseVal.value === x,
            tooltip: point?.querySelector('title')?.textContent
                ?? [...percentiles.querySelectorAll('title')].at(-1)?.textContent,
        };
        panel.scrollLeft = 0;
    }

    const versionLabel = all('.run-details dt').filter((dt) => dt.textContent.trim() === 'Version');
    const version = versionLabel.length === 1 ? versionLabel[0].nextElementSibling : null;
    return {
        version: version?.innerText.trim(),
        metadata: document.querySelector('.header .meta')?.innerText ?? '',
        cards: text('.indicator .value'),
        banners: text('.banner, .slo-summary'),
        charts: svgs.length,
        clipping: Math.max(0, ...clipped),
        label: minLabel,
        issues,
        stepScroll,
        tail,
        tailCount: ticks.length,
        lastTick: labels.filter(t => t.ownerSVGElement === percentiles
            && /^p[0-9.]+$/.test(t.textContent.trim())).at(-1)?.textContent.trim(),
        redacted: document.body.innerText.includes('<redacted>'),
    };
}"""


class AuditError(ValueError):
    """A release report did not meet the browser audit contract."""


def report_files(root: Path) -> dict[str, list[Path]]:
    """Require the expected report set in each QA group."""
    inventory = {}
    for group, expected in REPORTS.items():
        reports = sorted((root / group).glob("*.html"))
        actual = {path.stem for path in reports}
        if actual != expected:
            raise AuditError(
                f"{group}: missing reports {sorted(expected - actual)}, "
                f"unexpected reports {sorted(actual - expected)}"
            )
        inventory[group] = reports
    return inventory


def read_json(path: Path) -> Any:
    """Read a JSON artifact emitted by the release run."""
    return json.loads(path.read_text(encoding="utf-8"))


def paired_results(folder: Path) -> dict[str, dict[str, Any]]:
    """Find the results for each report, using server observations where needed."""
    if folder.name == "journeys":
        return {
            f"prolonged-{index}": entry
            for index, entry in enumerate(read_json(folder / "wiki-batch.json")["endpoints"], 1)
        }
    if folder.name.startswith("boundary-"):
        return {name: read_json(folder / f"{name}.json") for name in REPORTS[folder.name]}

    results = {
        name: read_json(folder / f"{name}.json") for name in CORE_REPORTS if name != "export"
    }
    for prefix, artifact in BATCH_REPORTS.items():
        results.update(
            {
                f"{prefix}-{index}": entry
                for index, entry in enumerate(
                    read_json(folder / f"{artifact}.json")["endpoints"], 1
                )
            }
        )

    observations = {case["case"]: case["server"] for case in read_json(folder / "cases.json")}
    # These two cases deliberately lack JSON output. Use independent server observations.
    results["export"] = {
        "total_requests": sum(observations["export-error"].values()),
        "total_errors": 0,
    }
    results.update(
        {
            f"retained-{index}": {"total_requests": count, "total_errors": 0}
            for index, count in enumerate(observations["write-error"].values(), 1)
        }
    )
    return results


def check_source(path: Path) -> None:
    """Reject external asset markup, scripts and raw test credentials before opening."""
    source = html.unescape(path.read_text(encoding="utf-8"))
    if UNSAFE_HTML.search(source):
        raise AuditError("unsafe markup or unredacted test credential")


def check_layout(
    row: dict[str, Any],
    stem: str,
    width: int,
    version: str,
    expected: dict[str, Any],
    baseline: tuple[list[str], list[str]],
) -> None:
    """Validate responsive geometry and match rendered values with release evidence."""
    problems = list(row["issues"])
    cards = row["cards"]
    if row["version"] != version:
        problems.append(f"report Version must be {version}")
    if "pywrkr_version" in expected and expected["pywrkr_version"] != version:
        problems.append(f"paired JSON version must be {version}")
    if "started_at" in expected and not row["metadata"].rstrip().endswith(expected["started_at"]):
        problems.append("report start time differs from this run's result")
    if len(cards) != 8 or not all(cards):
        problems.append("eight populated summary cards are required")
    elif (
        cards[0] != f"{expected['total_requests']:,}"
        or cards[3].split()[0] != f"{expected['total_errors']:,}"
    ):
        problems.append("summary counts differ from this run's result")
    if (cards, row["banners"]) != baseline:
        problems.append("cards or banners changed at this viewport")
    if row["charts"] != (5 if stem == "formats" else 4):
        problems.append("unexpected number of charts")
    if row["clipping"]:
        problems.append(f"chart labels clipped by {row['clipping']:.2f}px")
    if stem == "flow" and width <= 390 and not row["stepScroll"]:
        problems.append("mobile step table cannot reach its last column")
    if stem == "formats" and not row["redacted"]:
        problems.append("missing redacted credential marker")
    tail = expected.get("percentiles", {}).get("p99.99")
    if stem in REPORTS["boundary-ghcr-arm64"]:
        count = int(stem)
        if expected["total_requests"] != count or (tail is not None) != (count >= 10000):
            problems.append("p99.99 sample threshold or boundary request count is incorrect")
    if stem in REPORTS["boundary-ghcr-arm64"] or stem == "prolonged-3":
        last = "p99.9" if stem == "9999" else "p99.99"
        if row.get("lastTick") != last or last not in expected["percentiles"]:
            problems.append(f"expected final percentile {last} in chart and JSON")
        if stem == "prolonged-3" and expected["total_requests"] < 10000:
            problems.append("orders batch did not reach 10,000 samples")
    if tail is None:
        if row["tailCount"]:
            problems.append("unexpected p99.99 tick")
    else:
        try:
            check_tail(row["tail"], tail)
        except AuditError as exc:
            problems.append(str(exc))
    if problems:
        raise AuditError("; ".join(problems))


def check_tail(tail: dict[str, Any] | None, seconds: float) -> None:
    """Check p99.99 tick geometry, alignment and rounded point tooltip value."""
    if tail is None:
        raise AuditError("missing or duplicate p99.99 tick")
    if min(tail["chartRight"], tail["left"], tail["right"]) <= 0 or not tail["aligned"]:
        raise AuditError("p99.99 label is clipped or misaligned with its point")
    tooltip = re.fullmatch(r"p99\.99: ([\d,.]+) ms", tail.get("tooltip") or "")
    milliseconds = seconds * 1000
    tolerance = 0.50001 if milliseconds >= 100 else 0.00501
    if not tooltip or not math.isclose(
        float(tooltip[1].replace(",", "")), milliseconds, rel_tol=0, abs_tol=tolerance
    ):
        raise AuditError("p99.99 tooltip differs from the measured percentile")


def take_screenshots(page: Page, stem: str, width: int, directory: Path) -> None:
    """Save the full page and the applicable chart and scroll-position images."""
    if width not in SCREEN_WIDTHS:
        return
    page.evaluate("window.scrollTo(0, 0)")
    page.screenshot(path=directory / f"{stem}-{width}.png", full_page=True)
    if stem in {"prolonged-3", "10000"}:
        panel = page.locator(PERCENTILE_SELECTOR).locator("..")
        panel.evaluate("(element) => element.scrollLeft = element.scrollWidth")
        panel.screenshot(path=directory / f"percentiles-{width}.png")
        panel.evaluate("(element) => element.scrollLeft = 0")
    if width == 390 and stem in {"flow", "formats"}:
        title = "Per-Step Breakdown" if stem == "flow" else "Requests per Second Over Time"
        card = page.locator(".chart-card").filter(has=page.locator("h3", has_text=title))
        panel = card.locator(".table-scroll, .chart-scroll")
        card.screenshot(path=directory / f"{stem}-left.png")
        panel.evaluate("(element) => element.scrollLeft = element.scrollWidth")
        card.screenshot(path=directory / f"{stem}-right.png")
        panel.evaluate("(element) => element.scrollLeft = 0")


def audit(root: Path, version: str) -> dict[str, Any]:
    """Validate all 99 reports in installed Google Chrome and write browser evidence."""
    from playwright.sync_api import sync_playwright

    inventory = report_files(root)
    rows: list[dict[str, Any]] = []
    visible = []
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel="chrome", headless=True)
        chrome = browser.version
        print(f"Google Chrome {chrome} (offline)", flush=True)
        context = browser.new_context(offline=True)
        page = context.new_page()
        browser_errors: list[str] = []
        page.on("pageerror", lambda _: browser_errors.append("page script error"))
        page.on(
            "request",
            lambda request: (
                browser_errors.append("non-local resource request")
                if not request.url.startswith("file:")
                else None
            ),
        )
        for group, files in inventory.items():
            folder = root / group
            results = paired_results(folder)
            if results.keys() != REPORTS[group]:
                raise AuditError(f"{group}: report names differ from paired results")
            screens = folder / "screens"
            screens.mkdir(exist_ok=True)
            for path in files:
                report = path.relative_to(root).as_posix()
                try:
                    check_source(path)
                except AuditError as exc:
                    raise AuditError(f"{report}: {exc}") from exc
                browser_errors.clear()
                page.set_viewport_size({"width": WIDTHS[0], "height": 844})
                page.goto(path.resolve().as_uri())
                for width in WIDTHS:
                    page.set_viewport_size({"width": width, "height": 844})
                    row = page.evaluate(MEASURE, PERCENTILE_SELECTOR)
                    if width == WIDTHS[0]:
                        baseline = row["cards"], row["banners"]
                    row["issues"].extend(browser_errors)
                    try:
                        check_layout(row, path.stem, width, version, results[path.stem], baseline)
                    except AuditError as exc:
                        raise AuditError(f"{report} at {width}px: {exc}") from exc
                    take_screenshots(page, path.stem, width, screens)
                    if row["tail"]:
                        tail = row["tail"]
                        visible.append(min(tail["left"], tail["right"], tail["chartRight"]))
                    rows.append(
                        {
                            "report": report,
                            "width": width,
                            "label": row["label"],
                            "clipping": row["clipping"],
                            "p99_99": row["tail"],
                        }
                    )
            print(f"{group}: {len(files) * len(WIDTHS)} layouts passed", flush=True)
        context.close()
        browser.close()
    summary = {
        "chrome": chrome,
        "reports": sum(map(len, inventory.values())),
        "layouts": len(rows),
        "clipped_layouts": sum(row["clipping"] > 0 for row in rows),
        "min_height": min(row["label"] for row in rows),
        "p99_99_views": len(visible),
        "min_visible": min(visible),
    }
    evidence = {"summary": summary, "layouts": rows}
    (root / "audit.json").write_text(json.dumps(evidence, indent=2) + "\n", encoding="utf-8")
    return evidence


def check_inventory(archive: ZipFile) -> None:
    """Verify the complete deliverable, including the chart and scroll detail shots."""
    reports = {f"{group}/{name}.html" for group, names in REPORTS.items() for name in names}
    screens = {
        f"{group}/screens/{name}-{width}.png"
        for group, names in REPORTS.items()
        for name in names
        for width in SCREEN_WIDTHS
    }
    for group in PLATFORMS:
        for name in ("flow", "formats"):
            screens.update(f"{group}/screens/{name}-{edge}.png" for edge in ("left", "right"))
    for group in ("journeys", *(f"boundary-{platform}" for platform in PLATFORMS)):
        screens.update(f"{group}/screens/percentiles-{width}.png" for width in SCREEN_WIDTHS)
    required = (
        reports
        | screens
        | {
            "QA.html",
            "run.json",
            "audit.json",
            "case-results.json",
            "journeys/wiki-batch.json",
            "journeys/checks.json",
        }
    )
    if set(archive.namelist()) != required or len(archive.namelist()) != len(required):
        raise AuditError("Unexpected or missing files in the QA archive")


def check_viewer(bundle: Path) -> None:
    """Exercise the packaged viewer after extraction, without the original evidence tree."""
    from playwright.sync_api import sync_playwright

    with TemporaryDirectory() as tmp, ZipFile(bundle) as archive, sync_playwright() as pw:
        check_inventory(archive)
        archive.extractall(tmp)
        browser = pw.chromium.launch(channel="chrome", headless=True)
        page = browser.new_page(offline=True)
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.goto((Path(tmp) / "QA.html").as_uri())
        if page.locator("#report option").count() != sum(map(len, REPORTS.values())):
            raise AuditError("Incomplete viewer menu")
        page.select_option("#report", "ghcr-arm64/flow.html")
        page.select_option("#width", "390")
        page.frame_locator("#preview").get_by_text("Per-Step Breakdown").wait_for()
        if (
            page.locator("#preview").evaluate("el => el.clientWidth") != 390
            or page.locator("#capture").get_attribute("href") != "ghcr-arm64/screens/flow-390.png"
        ):
            raise AuditError("Viewer did not load the matching mobile capture")
        for width in WIDTHS:
            page.set_viewport_size({"width": width, "height": 850})
            if page.evaluate("document.documentElement.scrollWidth > innerWidth"):
                raise AuditError(f"Viewer overflow at {width}px")
        browser.close()
        if errors:
            raise AuditError(f"Viewer errors: {errors}")
        print(f"Verified the offline viewer and {len(archive.namelist())} archive entries")


def main() -> None:
    """Run the release browser audit."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output_root", type=Path, help="release QA output directory")
    parser.add_argument("--viewer", action="store_true", help="check the final publication ZIP")
    parser.add_argument("version", help="expected pywrkr version")
    args = parser.parse_args()
    try:
        if args.viewer:
            check_viewer(args.output_root / f"pywrkr-{args.version}-qa.zip")
            return
        result = audit(args.output_root, args.version)
    except (AuditError, KeyError, FileNotFoundError, json.JSONDecodeError) as exc:
        parser.exit(1, f"Chrome audit failed: {exc}\n")
    print(json.dumps(result["summary"]), flush=True)


if __name__ == "__main__":
    main()
