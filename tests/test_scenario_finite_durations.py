import pytest

from pywrkr.config import load_scenario
from tests.test_scenario_load_checks import refused


@pytest.mark.parametrize("field", ["hold", "assert_max_latency"])
@pytest.mark.parametrize(
    "suffix,value",
    [
        ("yaml", ".inf"),
        ("yaml", ".nan"),
        ("yaml", "-.inf"),
        ("json", "1e999"),
        ("json", "9" * 400),
        ("json", '"' + "9" * 400 + 'ms"'),
    ],
)
def test_non_finite_scenario_duration_is_usage_error(tmp_path, capsys, field, suffix, value):
    target = '"ws": "ws://127.0.0.1:1/ws"' if field == "hold" else '"path": "/"'
    path = tmp_path / f"scenario.{suffix}"
    path.write_text('{"steps": [{' + target + f', "{field}": {value}' + "}]}")
    with pytest.raises(ValueError, match=f"Step 0 '{field}'.*finite"):
        load_scenario(str(path))
    message = refused(capsys, str(path), "-n", "1")
    assert field in message
    assert "finite" in message
