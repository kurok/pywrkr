"""Rate-dependent options should follow the same contract in both API forms."""

import asyncio
from unittest.mock import AsyncMock

import pytest

from pywrkr import Config, api, arun, run
from pywrkr.traffic_profiles import SineProfile

URL = "http://127.0.0.1:1"


@pytest.mark.parametrize("entry", ["run", "arun", "config"])
@pytest.mark.parametrize(
    ("options", "message"),
    [
        ({"rate_ramp": 1}, "rate_ramp requires rate"),
        ({"fail_on_rate": 99}, "fail_on_rate requires rate"),
        ({"traffic_profile": SineProfile()}, "traffic_profile requires rate"),
        (
            {"rate": 5, "rate_ramp": 1, "traffic_profile": SineProfile()},
            "traffic_profile cannot be combined with rate_ramp",
        ),
        ({"rate": 5, "fail_on_rate": -1}, "fail_on_rate must be"),
        ({"rate": 5, "fail_on_rate": 0}, "fail_on_rate must be"),
        ({"rate": 5, "fail_on_rate": 101}, "fail_on_rate must be"),
        ({"rate": 5, "rate_ramp": 1, "duration": None}, "rate_ramp requires duration"),
        (
            {"rate": 5, "traffic_profile": SineProfile(), "duration": None},
            "traffic_profile requires duration",
        ),
    ],
)
def test_invalid_rate_options(monkeypatch, entry, options, message):
    monkeypatch.setattr(api, "run_benchmark", AsyncMock(side_effect=AssertionError))
    # Keep a valid explicit duration unless a case tests duration=None.
    options = {"num_requests": 1, "connections": 1, "duration": 1, **options}
    with pytest.raises(ValueError, match=message):
        if entry == "config":
            run(Config(url=URL, **options))
        elif entry == "arun":
            asyncio.run(arun(URL, **options))
        else:
            run(URL, **options)


@pytest.mark.parametrize(
    "options",
    [
        {"fail_on_rate": 0.01},
        {"fail_on_rate": 100},
        {"rate_ramp": 1},
        {"traffic_profile": SineProfile()},
    ],
)
def test_accepts_valid_rate_options(options):
    api._build_config(URL, {"rate": 100, **options})
