"""Tests for the fixture utilities used inside the published Docker image."""

import asyncio
import sys
from pathlib import Path

import pytest

CASES = Path(__file__).with_name("cases")


@pytest.fixture
def fixture_helpers(monkeypatch):
    monkeypatch.syspath_prepend(str(CASES))
    import fixture_helpers

    return fixture_helpers


def test_timeout_logs_partial_output_and_reaps_child(fixture_helpers, tmp_path):
    log = tmp_path / "hung.log"

    async def launch():
        args = [sys.executable, "-u", "-c", "import time; print('started'); time.sleep(30)"]
        async with fixture_helpers.child_process(args) as child:
            result = await fixture_helpers.capture(child, timeout=1, log=log)
            assert child.returncode is not None
            return result

    result = asyncio.run(launch())
    assert result.returncode == 124
    assert "started" in log.read_text()
    assert "Timed out" in log.read_text()


def test_fixture_rejects_mismatched_release_version(fixture_helpers, monkeypatch):
    monkeypatch.setenv("QA_VERSION", "0.0.0")
    monkeypatch.setattr(fixture_helpers, "version", lambda _: "1.0.0")
    with pytest.raises(AssertionError, match=r"expected 0\.0\.0, found 1\.0\.0"):
        fixture_helpers.check_image()


@pytest.mark.parametrize(
    "extra,host",
    [("", "localhost"), (" --extra", "localhost"), ("", "external.invalid")],
)
def test_batch_example_must_match_the_local_workload(
    fixture_helpers, tmp_path, monkeypatch, extra, host
):
    monkeypatch.setattr(fixture_helpers, "WIKI", tmp_path)
    page = tmp_path / "Testing-Multiple-URLs.md"
    base = f"http://{host}:8080"
    urls = f"# Pages\n{base}/\n{base}/api/users\nPOST {base}/api/orders\n"
    cmd = "pywrkr --url-file urls.txt -c 50 -d 30"
    example = "```text\n" + urls + "```\n```bash\n"
    page.write_text(example + cmd + extra + "\n```")
    if extra or host != "localhost":
        with pytest.raises(ValueError):
            fixture_helpers.batch_example()
    else:
        assert fixture_helpers.batch_example() == (urls, cmd)
    page.write_text(example + 'python -c "print(123)"\n```')
    with pytest.raises(ValueError):
        fixture_helpers.batch_example()
