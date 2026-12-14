"""Input validation for --basic-auth, --verbosity and URL characters (#361)."""

from __future__ import annotations

import json
import sys
from unittest.mock import AsyncMock, patch

import pytest

import pywrkr
from pywrkr.config import (
    BenchmarkConfig,
    check_basic_auth,
    check_url_chars,
    check_verbosity,
    load_scenario,
)
from pywrkr.distributed import check_worker_target
from pywrkr.main import main
from pywrkr.multi_url import load_url_file

BASE = "http://127.0.0.1:9/"


def cli(argv, capsys):
    with patch.object(sys, "argv", ["pywrkr", *argv]):
        with pytest.raises(SystemExit) as exc:
            main()
    out, err = capsys.readouterr()
    assert "Traceback" not in err
    return exc.value.code, out, err


def cli_accepts(argv, capsys) -> bool:
    """True when the argument validation passes (the run itself is stubbed)."""
    with (
        patch.object(sys, "argv", ["pywrkr", *argv]),
        patch("pywrkr.main.run_benchmark", new_callable=AsyncMock) as run,
    ):
        run.return_value = (None, 0)
        try:
            main()
        except SystemExit as exc:
            return exc.code != 2
        finally:
            capsys.readouterr()
    return True


# --- helpers -----------------------------------------------------------------


@pytest.mark.parametrize("value", ["user:", ":pass", ":", "u:p:q", "user:pass"])
def test_basic_auth_valid(value):
    check_basic_auth(value)


@pytest.mark.parametrize("value", ["useronly", "", None, 5])
def test_basic_auth_invalid_never_echoes(value):
    with pytest.raises(ValueError, match="expects user:pass") as exc:
        check_basic_auth(value)
    assert "useronly" not in str(exc.value)


@pytest.mark.parametrize("value", [0, 1, 2, 3, 4])
def test_verbosity_valid(value):
    check_verbosity(value)


@pytest.mark.parametrize("value", [-1, 5, 99, True, "2", 2.0, None])
def test_verbosity_invalid(value):
    with pytest.raises(ValueError, match="between 0 and 4"):
        check_verbosity(value)


@pytest.mark.parametrize("bad", [" ", "\t", "\n", "\r", "\x00", "\x7f"])
def test_url_chars_rejects_with_position_only(bad):
    url = f"http://user:secret@h/a{bad}b"
    with pytest.raises(ValueError, match="at position 22") as exc:
        check_url_chars(url, " in test")
    assert "secret" not in str(exc.value)
    assert "in test" in str(exc.value)


def test_url_chars_accepts_encoded():
    check_url_chars("http://h/a%20b?q=1&r=%09")


# --- CLI ---------------------------------------------------------------------


def test_cli_basic_auth_without_colon_exits_64(capsys):
    code, _, err = cli([BASE, "-A", "useronly"], capsys)
    assert code == 64
    assert "--basic-auth (-A) expects user:pass" in err
    assert "useronly" not in err.replace("--basic-auth", "")


@pytest.mark.parametrize("value", ["user:", ":p", "u:p:q"])
def test_cli_basic_auth_accepted(value, capsys):
    assert cli_accepts([BASE, "-A", value, "-n", "1"], capsys)


@pytest.mark.parametrize("value", ["-1", "5", "99"])
def test_cli_verbosity_out_of_range_exits_64(value, capsys):
    code, _, err = cli([BASE, f"-v={value}"], capsys)
    assert code == 64
    assert "--verbosity (-v) must be between 0 and 4" in err


@pytest.mark.parametrize("value", ["0", "1"])
def test_cli_verbosity_accepted(value, capsys):
    assert cli_accepts([BASE, "-v", value, "-n", "1"], capsys)


@pytest.mark.parametrize("bad", [" ", "\t", "\n"])
def test_cli_positional_url_whitespace_exits_64(bad, capsys):
    code, _, err = cli([f"http://h.invalid/a{bad}b"], capsys)
    assert code == 64
    assert "whitespace or a control character at position 18" in err
    assert "h.invalid" not in err


@pytest.mark.parametrize("bad", [" ", "\t", "\n"])
def test_cli_url_file_whitespace_exits_64(bad, tmp_path, capsys):
    f = tmp_path / "urls.txt"
    f.write_bytes(f"http://h.invalid/a{bad}b\n".encode())
    code, _, err = cli(["--url-file", str(f)], capsys)
    assert code == 64
    assert "h.invalid" not in err


def _scenario(tmp_path, path):
    f = tmp_path / "s.json"
    f.write_text(json.dumps({"name": "s", "steps": [{"path": path}]}))
    return f


@pytest.mark.parametrize("bad", [" ", "\t", "\n"])
def test_cli_scenario_path_whitespace_exits_64(bad, tmp_path, capsys):
    f = _scenario(tmp_path, f"/a{bad}b")
    code, _, err = cli([BASE, "--scenario", str(f)], capsys)
    assert code == 64
    assert "scenario step 1 path contains whitespace" in err
    assert "/a" not in err.split("position")[0].split("step 0")[0]


def test_scenario_template_path_is_skipped(tmp_path):
    scenario = load_scenario(str(_scenario(tmp_path, "/a ${id}")))
    assert scenario.steps[0].path == "/a ${id}"


def test_scenario_encoded_path_accepted(tmp_path):
    assert load_scenario(str(_scenario(tmp_path, "/a%20b"))).steps[0].path == "/a%20b"


def test_cli_percent_encoded_url_accepted(capsys):
    assert cli_accepts(["http://127.0.0.1:9/a%20b", "-n", "1"], capsys)


# --- url-file ----------------------------------------------------------------


@pytest.mark.parametrize("line", ["http://h/a b", "GET http://h/a b", "http://h/a\tb"])
def test_url_file_trailing_text_raises(line, tmp_path):
    f = tmp_path / "u.txt"
    f.write_text(line + "\n")
    with pytest.raises(ValueError, match="Invalid line 1 .*unexpected text after the URL"):
        load_url_file(str(f))


def test_url_file_method_and_url_still_work(tmp_path):
    f = tmp_path / "u.txt"
    f.write_text("GET http://h/x\nhttp://h/a%20b\n")
    entries = load_url_file(str(f))
    assert [(e.method, e.url) for e in entries] == [
        ("GET", "http://h/x"),
        ("GET", "http://h/a%20b"),
    ]


# --- library -----------------------------------------------------------------


@pytest.mark.parametrize(
    "kwargs",
    [{"basic_auth": "useronly"}, {"verbosity": 99}, {"verbosity": -1}],
)
def test_run_rejects_bad_option(kwargs):
    with pytest.raises(ValueError):
        pywrkr.run(BASE, num_requests=1, **kwargs)


def test_run_rejects_whitespace_url():
    with pytest.raises(ValueError, match="whitespace"):
        pywrkr.run("http://127.0.0.1:9/a b", num_requests=1)


def test_run_rejects_bad_config_object():
    with pytest.raises(ValueError):
        pywrkr.run(BenchmarkConfig(url=BASE, basic_auth="nocolon"))


# --- distributed worker ------------------------------------------------------


@pytest.mark.parametrize(
    "config",
    [
        BenchmarkConfig(url="http://10.0.0.1/a b"),
        BenchmarkConfig(url="http://10.0.0.1/a\tb"),
        BenchmarkConfig(url="http://10.0.0.1/", basic_auth="nocolon"),
        BenchmarkConfig(url="http://10.0.0.1/", verbosity=99),
    ],
)
def test_worker_refuses_bad_master_config(config):
    with pytest.raises(ValueError):
        check_worker_target(config)


def test_worker_accepts_good_master_config():
    check_worker_target(BenchmarkConfig(url="http://10.0.0.1/a%20b", basic_auth="u:", verbosity=4))


# --- importers and review follow-ups -------------------------------------------


def test_har_url_file_encodes_spaces_and_loads(tmp_path):
    from pywrkr.har_import import HarEntry, har_to_url_file

    text = har_to_url_file(
        [
            HarEntry(url="http://h/a b%20c", method="POST", time_ms=1),
            HarEntry(url="http://h/x y", method="GET", time_ms=1),
        ]
    )
    assert "a%20b%20c" in text and "x%20y" in text
    f = tmp_path / "u.txt"
    f.write_text(text)
    entries = load_url_file(str(f))
    assert [(e.method, e.url) for e in entries] == [
        ("POST", "http://h/a%20b%20c"),
        ("GET", "http://h/x%20y"),
    ]


def test_har_scenario_path_with_space_loads(tmp_path):
    from pywrkr.har_import import HarEntry, HarImportConfig, har_to_scenario

    scenario = har_to_scenario(
        [HarEntry(url="http://h/a b?q=1 2", method="GET", time_ms=1)], HarImportConfig()
    )
    f = tmp_path / "s.json"
    f.write_text(json.dumps(scenario))
    assert load_scenario(str(f)).steps[0].path == "/a%20b?q=1%202"


def test_openapi_literal_path_with_space_is_encoded_and_loads(tmp_path):
    from pywrkr.openapi_import import openapi_to_scenario

    spec = {
        "openapi": "3.0.0",
        "info": {"title": "t", "version": "1"},
        "paths": {
            "/my items/{id}": {
                "get": {
                    "parameters": [{"name": "id", "in": "path", "required": True}],
                    "responses": {"200": {"description": "ok"}},
                }
            }
        },
    }
    scenario = openapi_to_scenario(spec).scenario
    path = scenario["steps"][0]["path"]
    assert path == "/my%20items/${id}"
    f = tmp_path / "s.json"
    f.write_text(json.dumps(scenario))
    load_scenario(str(f))


def test_verbosity_message_shows_repr_for_strings():
    with pytest.raises(ValueError, match="got '2'"):
        check_verbosity("2")


def test_scenario_step_numbers_are_one_based(tmp_path):
    f = tmp_path / "s.json"
    f.write_text(json.dumps({"name": "s", "steps": [{"path": "/ok"}, {"path": "/a b"}]}))
    with pytest.raises(ValueError, match="scenario step 2 path"):
        load_scenario(str(f))


def test_autofind_basic_auth_reports_autofind_first(capsys):
    code, _, err = cli([BASE, "--autofind", "-A", "useronly"], capsys)
    assert code == 64
    assert "not supported in autofind" in err
