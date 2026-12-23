"""Step names and body values that a worker cannot use are refused at load time (#676)."""

from __future__ import annotations

import datetime
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

import pytest

from pywrkr.config import (
    BenchmarkConfig,
    Scenario,
    ScenarioStep,
    check_scenario_steps,
    load_scenario,
)
from tests.test_usage_exit_code import cli

pytest.importorskip("yaml")


@pytest.fixture
def server():
    """A local server; yields its URL and the list of (path, body) it received."""
    seen: list[tuple[str, bytes]] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append((self.path, self.rfile.read(int(self.headers.get("Content-Length", 0)))))
            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()

        do_POST = do_GET

        def log_message(self, *args):
            """Keep the test output clean."""

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    Thread(target=httpd.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{httpd.server_port}", seen
    httpd.shutdown()
    httpd.server_close()


def _load(tmp_path, second_step: str) -> Scenario:
    path = tmp_path / "flow.yaml"
    path.write_text("steps:\n- {name: ping, path: /ping}\n- " + second_step + "\n")
    return load_scenario(str(path))


@pytest.mark.parametrize(
    ("step", "message"),
    [
        ("{path: /, name: [login]}", "'name' must be a string, got list"),
        ("{path: /, name: {a: b}}", "'name' must be a string, got dict"),
        ("{path: /, name: 404}", "'name' must be a string, got int; write '404' in quotes"),
        (
            "{path: /, name: 2026-12-22}",
            "'name' must be a string, got date; write '2026-12-22' in quotes",
        ),
        (
            "{path: /, body: {arrival: 2026-12-22}}",
            "'body'['arrival'] must be a JSON value, got date; write '2026-12-22' in quotes",
        ),
        (
            "{path: /, body: [1, {at: [2026-12-22 10:00:00]}]}",
            "'body'[1]['at'][0] must be a JSON value, got datetime; "
            "write '2026-12-22 10:00:00' in quotes",
        ),
        ("{path: /, body: {2026-12-22: 1}}", "'body' has a key that is not a string but a date"),
        ("{path: /, body: {a: !!binary aGk=}}", "'body'['a'] must be a JSON value, got bytes"),
        ("{path: /, body: {a: !!set {x, y}}}", "'body'['a'] must be a JSON value, got set"),
        ("{path: /, body: &loop [*loop]}", "'body'[0] contains itself"),
    ],
)
def test_unusable_values_are_refused(tmp_path, step, message):
    with pytest.raises(ValueError) as exc:
        _load(tmp_path, step)
    assert message in str(exc.value)
    assert str(exc.value).startswith("Scenario step 2 ")


def test_a_hand_built_step_is_checked_too():
    """This check also covers the library API and a config from a distributed master."""
    deep: list = []
    for _ in range(100_000):
        deep = [deep]
    for step, message in (
        (ScenarioStep(path="/", name=["a"]), "'name' must be a string"),
        (ScenarioStep(path="/", body={"d": datetime.date(2026, 12, 22)}), "JSON value, got date"),
        (ScenarioStep(path="/", body=deep), "nested too deeply"),
    ):
        config = BenchmarkConfig(url="http://127.0.0.1:1", scenario=Scenario(steps=[step]))
        with pytest.raises(ValueError, match=message):
            check_scenario_steps(config)


def test_usable_values_still_load(tmp_path):
    body = "{1: one, n: null, t: true, f: 1.5, s: '2026-12-22', a: &x [1], b: *x}"
    step = _load(tmp_path, f"{{path: /, name: '404', body: {body}}}").steps[1]
    assert step.name == "404"
    assert json.loads(json.dumps(step.body))["b"] == [1]


@pytest.mark.parametrize("name", ["null", "''"])
def test_an_empty_name_means_the_default_one(tmp_path, name):
    assert _load(tmp_path, f"{{path: /a, name: {name}}}").steps[1].name == "Step 2: GET /a"


@pytest.mark.parametrize(
    "bad", ["{name: [login], path: /b}", "{method: POST, path: /b, body: {arrival: 2026-12-22}}"]
)
def test_nothing_is_sent_when_a_later_step_is_unusable(tmp_path, server, bad):
    url, seen = server
    flow = tmp_path / "flow.yaml"
    flow.write_text(f"steps:\n- {{path: /a}}\n- {bad}\n")
    done = cli(url, "-n", "2", "-c", "1", "--scenario", str(flow))
    assert done.returncode == 64, done
    assert "Traceback" not in done.stderr
    assert seen == []


def test_a_quoted_date_is_sent(tmp_path, server):
    url, seen = server
    flow = tmp_path / "flow.yaml"
    flow.write_text(
        "steps:\n- {path: /a}\n- {method: POST, path: /b, body: {arrival: '2026-12-22'}}\n"
    )
    done = cli(url, "-n", "2", "-c", "1", "--scenario", str(flow))
    assert done.returncode == 0, done
    assert seen == [("/a", b""), ("/b", b'{"arrival": "2026-12-22"}')]
