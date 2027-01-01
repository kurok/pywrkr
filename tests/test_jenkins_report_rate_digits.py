"""The Jenkins report must show a byte rate below 1 KB/s with a readable number of digits."""

import importlib.util
import re
from pathlib import Path

import pytest

import pywrkr
from pywrkr.config import WorkerStats
from pywrkr.reporting import build_results_dict

SCRIPT = Path(pywrkr.__file__).resolve().parents[2] / "infra" / "jenkins" / "generate_report.py"


def load_report():
    spec = importlib.util.spec_from_file_location("generate_report", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def rates(total_bytes, duration):
    module = load_report()
    stats = WorkerStats()
    stats.total_requests, stats.total_bytes = 3, total_bytes
    html = module.generate_html(build_results_dict(stats, duration, 1))
    found = re.findall(r"([\d.]+ [KMG]?B/s)", html)
    assert len(found) == 2
    return found


@pytest.mark.parametrize(
    "total_bytes, shown", [(100, r"33\.\d{1,2} B/s"), (307200, r"99\.\d\d KB/s")]
)
def test_transfer_rate_digits(total_bytes, shown):
    # 307200 bytes (the KB branch) is the control: it passes on the audited commit.
    for text in rates(total_bytes, 3.0123456789):
        assert re.fullmatch(shown, text), text


def test_a_total_stays_a_whole_number():
    module = load_report()
    stats = WorkerStats()
    stats.total_requests, stats.total_bytes = 3, 100
    html = module.generate_html(build_results_dict(stats, 3.0, 1))
    assert "<td>100 B</td>" in html
