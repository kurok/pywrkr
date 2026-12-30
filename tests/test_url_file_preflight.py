"""TLS preflight uses the endpoints selected by ``--url-file``."""

import pytest

from pywrkr.compare import EXIT_USAGE
from pywrkr.main import _build_parser, _parse_and_validate_args


@pytest.fixture(autouse=True)
def clean_preflight_environment(monkeypatch):
    for key in (
        "PYWRKR_SSL_VERIFY",
        "PYWRKR_CA_BUNDLE",
        "PYWRKR_ALLOW_INSECURE_CREDENTIALS",
        "PYWRKR_BASIC_AUTH",
        "PYWRKR_COOKIE",
        "PYWRKR_HEADERS",
    ):
        monkeypatch.delenv(key, raising=False)


def _preflight(*argv):
    parser = _build_parser()
    _parse_and_validate_args(parser, parser.parse_args(["-n", "1", *argv]))


@pytest.mark.parametrize(
    "options",
    [
        [],
        ["-A", "demo:demo"],
        ["-A", "demo:demo", "--allow-insecure-credentials"],
        ["--ca-bundle", "missing.pem"],
    ],
    ids=["no-tls-note", "basic-auth", "no-opt-out-warning", "unused-ca-bundle"],
)
def test_url_file_ignores_positional_https_target(tmp_path, monkeypatch, capsys, options):
    monkeypatch.chdir(tmp_path)
    urls = tmp_path / "urls.txt"
    urls.write_text("http://first.test/\nGET http://second.test/\n")

    _preflight("--url-file", str(urls), "https://unused.test/", *options)

    assert capsys.readouterr().err == ""


def test_url_file_ignores_positional_userinfo_with_https_entry(tmp_path, capsys):
    urls = tmp_path / "urls.txt"
    urls.write_text("https://target.test/\n")

    _preflight("--url-file", str(urls), "http://demo:demo@unused.test/")

    assert "NOTE: the target's TLS certificate is not verified" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("entry", "options", "error"),
    [
        ("https://target.test/", ["-A", "demo:demo"], "refusing to send credentials"),
        (
            "http://target.test/",
            ["--follow-redirects", "--ca-bundle", "missing.pem"],
            "--ca-bundle missing.pem",
        ),
        ("http://target.test/", ["wss://socket.test/"], "--url-file is not supported"),
    ],
    ids=["https-entry", "redirect-ca-bundle", "websocket-conflict"],
)
def test_url_file_keeps_active_target_checks(tmp_path, monkeypatch, capsys, entry, options, error):
    monkeypatch.chdir(tmp_path)
    urls = tmp_path / "urls.txt"
    urls.write_text(f"http://first.test/\n{entry}\n")
    with pytest.raises(SystemExit) as exc:
        _preflight("--url-file", str(urls), *options)

    assert exc.value.code == EXIT_USAGE
    assert error in capsys.readouterr().err
