"""Settings that used to be dropped, or to pass without a test (#561, #568, #570)."""

import http.server
import threading

import pytest

import pywrkr
from pywrkr.main import _build_parser, _validate_load_params, _validate_url_and_mode
from pywrkr.reporting import export_to_prometheus


@pytest.mark.parametrize(
    "option",
    [
        ["--scenario", "s.json"],
        ["--data", "a=b.csv"],
        ["--data-strategy", "a=loop"],
        ["--ramp-up", "1"],
        ["--http2"],
        ["--follow-redirects"],
        ["--no-read-body"],
        ["--no-session-cookies"],
        ["--latency-breakdown"],
        ["--live"],
        ["--csv", "o.csv"],
        ["--html"],
        ["--html-report", "o.html"],
        ["--baseline", "b.json"],
        ["--save-baseline", "b.json"],
        ["--fail-on", "p95 > +1%"],
        ["--strict-config"],
        ["--compare-format", "json"],
    ],
    ids=lambda option: option[0],
)
def test_autofind_refuses_an_option_it_would_ignore(option, capsys):
    parser = _build_parser()
    args = parser.parse_args(["http://localhost/", "--autofind", *option])
    with pytest.raises(SystemExit) as info:
        _validate_url_and_mode(parser, args)
    assert info.value.code == 64
    assert option[0] in capsys.readouterr().err


def test_autofind_accepts_the_options_it_uses():
    parser = _build_parser()
    argv = ["http://localhost/", "--autofind", "--json", "o.json", "--tag", "a=b", "-c", "5"]
    argv += ["--think-time", "0", "--timeout", "3", "-R", "--no-keepalive"]
    args = parser.parse_args(argv)
    _validate_url_and_mode(parser, args)
    _validate_load_params(parser, args)


@pytest.fixture
def gateway():
    paths = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            paths.append(self.path)
            self.send_response(200)
            self.end_headers()

        def log_message(self, *args):
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_port}", paths
    server.shutdown()
    thread.join()
    server.server_close()


@pytest.mark.parametrize(
    ("suffix", "expected"),
    [
        ("", "/metrics/job/pywrkr"),
        ("/", "/metrics/job/pywrkr"),
        ("/?a=1", "/metrics/job/pywrkr?a=1"),
        ("/push?a=1&b=/x/", "/push/metrics/job/pywrkr?a=1&b=/x/"),
        ("/push#part", "/push/metrics/job/pywrkr"),
    ],
)
def test_push_path_goes_before_the_query(gateway, suffix, expected):
    base, paths = gateway
    assert export_to_prometheus({"total_requests": 1}, base + suffix, {})
    assert paths == [expected]


@pytest.mark.parametrize(
    "options",
    [
        {"duration": 0},
        {"duration": -1},
        {"duration": float("nan")},
        {"duration": None},
        {"threads": 0},
        {"connections": 0},
        {"num_requests": 0},
        {"users": 0},
        {"timeout_sec": 0},
        {"rate": 0},
        {"ramp_up": -1},
        {"think_time": -1},
        {"think_time_jitter": 2},
    ],
    ids=str,
)
def test_library_refuses_a_load_that_cannot_work(options):
    with pytest.raises(ValueError):
        pywrkr.run("http://127.0.0.1:1/", **options)


def test_library_checks_a_ready_made_config():
    with pytest.raises(ValueError, match="threads"):
        pywrkr.run(pywrkr.Config(url="http://127.0.0.1:1/", threads=0))
