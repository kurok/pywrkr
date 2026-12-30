import math

import pytest

from pywrkr.formatting import _step_decimals, format_duration


@pytest.mark.parametrize(
    ("seconds", "expected"),
    [
        (-2.0, "-2.00s"),
        (-1.0, "-1.00s"),
        (-0.001, "-1.00ms"),
        (-0.5, "-500.00ms"),
        (-0.0005, "-500.00us"),
        (0.0005, "500.00us"),
        (0.001, "1.00ms"),
        (0.5, "500.00ms"),
        (1.0, "1.00s"),
        (2.0, "2.00s"),
    ],
)
def test_format_duration_selects_units_by_magnitude(seconds, expected):
    assert format_duration(seconds) == expected


@pytest.mark.parametrize("step", [0.0, -1.0, math.inf, -math.inf, math.nan])
def test_step_decimals_returns_zero_for_nonpositive_or_nonfinite_steps(step):
    assert _step_decimals(step) == 0


def test_format_duration_preserves_step_precision():
    assert format_duration(1.234, step=0.001) == "1.2340s"
