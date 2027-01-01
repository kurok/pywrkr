"""The HTML latency cards distinguish a missing sample from a measured zero (#983)."""

import re

import pytest

from pywrkr.config import WorkerStats
from pywrkr.reporting import generate_gatling_html_report


@pytest.mark.parametrize(
    "requests, errors, samples, expected",
    [
        (0, 0, [], "n/a"),
        (1, 0, [], "n/a"),
        (1, 0, [0.0], "0.00us"),
        (1, 0, [0.01], "10.00ms"),
        (1, 1, [0.01], "n/a"),
    ],
)
def test_html_latency_cards(requests, errors, samples, expected):
    stats = WorkerStats()
    stats.total_requests = requests
    stats.errors = errors
    stats.latencies.extend(samples)

    html = generate_gatling_html_report(stats, 1.0, 1)
    cards = re.findall(
        r'<div class="label">(Mean|p95|p99) Latency</div>\s*<div class="value[^"]*">([^<]*)</div>',
        html,
    )
    assert dict(cards) == {"Mean": expected, "p95": expected, "p99": expected}
