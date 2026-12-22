import pytest

from pywrkr import Config
from pywrkr.reporting import rate_verdict
from pywrkr.traffic_profiles import CsvProfile, parse_traffic_profile


def test_short_csv_burst_counts_toward_rate_floor():
    profile = CsvProfile.from_points(
        "traffic.csv",
        [(0, 0), (0.1, 0), (0.1, 1000), (0.125, 1000), (0.125, 0)],
        False,
    )
    config = Config(
        url="http://127.0.0.1/", duration=600, rate=100, fail_on_rate=100, traffic_profile=profile
    )
    verdict = rate_verdict(config, 2, 600)
    assert verdict is not None
    assert verdict.target_rps * 600 == pytest.approx(25)
    assert verdict.floor_failed


def test_equal_steps_meet_full_rate_floor():
    config = Config(
        url="http://127.0.0.1/",
        duration=3,
        rate=100,
        fail_on_rate=100,
        traffic_profile=parse_traffic_profile("step:levels=0,300,0"),
    )
    verdict = rate_verdict(config, 300, 3)
    assert verdict.target_rps == 100
    assert verdict.passed
    assert not verdict.floor_failed
