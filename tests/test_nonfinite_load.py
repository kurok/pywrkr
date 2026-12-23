"""Non-finite load options must be refused before launching a runner (#591)."""

import asyncio
import math
import sys
from unittest.mock import AsyncMock, patch

import pytest

import pywrkr
from pywrkr.main import _build_parser, main
from pywrkr.traffic_profiles import parse_traffic_profile

URL = "http://127.0.0.1:8080/"


@pytest.mark.parametrize(
    ("flag", "options"),
    [
        ("--duration", "-c 1 --rate 2 -d nan"),
        ("--rate", "--rate nan -n 2 --json out.json"),
        ("--timeout", "--timeout nan -n 1"),
        ("--traffic-profile", "-c 1 -d 2 --rate 20 --traffic-profile step:nan --fail-on-rate 99"),
        ("--traffic-profile", "-d 2 --rate 20 --traffic-profile sine:cycles=1e400"),
    ],
)
def test_bad_cli_load_never_reaches_runner(flag, options, capsys, monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "argv", ["pywrkr", URL, *options.split()])
    with patch("pywrkr.main._determine_and_run_mode") as runner, pytest.raises(SystemExit) as exc:
        main()
    runner.assert_not_called()
    assert exc.value.code == 64
    assert flag in capsys.readouterr().err.splitlines()[-1]
    assert not (tmp_path / "out.json").exists()


@pytest.mark.parametrize(
    "flag",
    [
        "--duration",
        "--timeout",
        "--export-interval",
        "--ramp-up",
        "--think-time",
        "--think-jitter",
        "--rate",
        "--fail-on-rate",
        "--rate-ramp",
        "--max-error-rate",
        "--max-p95",
        "--step-duration",
        "--step-multiplier",
        "--ws-message-interval",
        "--ws-reply-timeout",
        "--ws-ping-interval",
        "--ws-close-timeout",
        "--ws-reconnect-delay",
    ],
)
@pytest.mark.parametrize("value", ["nan", "inf", "-inf", "1e400"])
def test_nonfinite_numeric_option_names_the_flag(flag, value, capsys):
    with pytest.raises(SystemExit) as exc:
        _build_parser().parse_args([URL, f"{flag}={value}"])
    assert exc.value.code == 64
    assert flag in capsys.readouterr().err.splitlines()[-1]


@pytest.mark.parametrize(
    "field",
    [
        "duration",
        "timeout_sec",
        "rate",
        "rate_ramp",
        "export_interval",
        "ramp_up",
        "think_time",
        "think_time_jitter",
        "fail_on_rate",
    ],
)
@pytest.mark.parametrize("value", [math.nan, math.inf, -math.inf])
def test_api_rejects_nonfinite_config_before_running(field, value):
    options = {field: value}
    with patch("pywrkr.api.run_benchmark", side_effect=AssertionError("runner started")) as runner:
        with pytest.raises(ValueError, match=field):
            pywrkr.run(pywrkr.Config(url=URL, **options))
        with pytest.raises(ValueError, match=field):
            pywrkr.run(URL, **options)
    runner.assert_not_awaited()


@pytest.mark.parametrize(
    "spec",
    [
        "step:1,1e400",
        "sine:cycles=nan",
        "square:cycles=inf",
        "sawtooth:cycles=-inf",
        "spike:interval=nan",
        "spike:spike_dur=inf",
        "spike:multiplier=1e400",
        "spike:baseline=nan",
    ],
)
def test_nonfinite_traffic_profile_parameters(spec):
    with pytest.raises(ValueError, match="finite"):
        parse_traffic_profile(spec)


@pytest.mark.parametrize(
    "field", ["max_p95", "max_error_rate", "step_multiplier", "timeout_sec", "think_time"]
)
@pytest.mark.parametrize("value", [math.nan, math.inf, -math.inf])
def test_run_autofind_rejects_nonfinite_values_before_any_load(field, value):
    config = pywrkr.AutofindConfig(url=URL, **{field: value})
    with patch("pywrkr.workers._run_autofind", new_callable=AsyncMock) as ramp:
        with pytest.raises(ValueError, match=f"{field} must be finite"):
            asyncio.run(pywrkr.run_autofind(config))
    ramp.assert_not_awaited()


def test_run_autofind_refuses_a_missing_timeout():
    """Every user crashed on it, and the ramp still ended with a verdict (#734)."""
    config = pywrkr.AutofindConfig(url=URL, timeout_sec=None)
    with patch("pywrkr.workers._run_autofind", new_callable=AsyncMock) as ramp:
        with pytest.raises(ValueError, match="timeout_sec must be finite .* got None"):
            asyncio.run(pywrkr.run_autofind(config))
    ramp.assert_not_awaited()
