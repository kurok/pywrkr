"""Every named input file: unreadable, with a byte order mark, and as a pipe (#699)."""

from __future__ import annotations

import json
import os
import subprocess
import sys

import pytest

from pywrkr.config import load_scenario
from pywrkr.feeders import load_feeder
from pywrkr.har_import import parse_har
from pywrkr.main import _build_parser, _resolve_body
from pywrkr.multi_url import load_url_file

URL = "http://127.0.0.1:9/"  # nothing listens there: a run ends in failed requests
RESULTS = json.dumps({"total_requests": 1, "percentiles": {"p95": 0.1}})
SPEC = {"openapi": "3.0.0", "info": {}, "servers": [{"url": URL}], "paths": {"/a": {"get": {}}}}
HAR = {"log": {"entries": [{"request": {"method": "GET", "url": URL + "a"}}]}}
SCENARIO = {"steps": [{"path": "/"}]}

# option: (arguments, content of the file, exit code when the content is used)
INPUTS = {
    "-p": ([URL, "-n", "1", "-m", "POST", "-p", "FILE"], "body", 1),
    "--url-file": (["-n", "1", "--url-file", "FILE"], URL + "a\n", 1),
    "--data": ([URL, "-n", "1", "--scenario", "s.json", "--data", "u=FILE"], "id\n1\n", 1),
    "--scenario": ([URL, "-n", "1", "--scenario", "FILE"], json.dumps(SCENARIO), 1),
    "--header": ([URL, "-n", "1", "-H", "@FILE"], "X-A: 1\n", 1),
    "--baseline": ([URL, "-n", "1", "--baseline", "FILE"], RESULTS, 1),
    "compare": (["compare", "FILE", "good.json"], RESULTS, 0),
    "summary": (["summary", "FILE"], RESULTS, 0),
    "har-import": (["har-import", "FILE"], json.dumps(HAR), 0),
    "openapi-import": (["openapi-import", "FILE"], json.dumps(SPEC), 0),
}


def _run(tmp_path, option, path, **kwargs):
    (tmp_path / "s.json").write_text(json.dumps(SCENARIO))
    (tmp_path / "good.json").write_text(RESULTS)
    argv = [arg.replace("FILE", path) for arg in INPUTS[option][0]]
    return subprocess.run(
        [sys.executable, "-m", "pywrkr", *argv],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=60,
        **kwargs,
    )


def _assert_content_was_used(option, done):
    assert done.returncode == INPUTS[option][2], done
    if done.returncode == 1:  # the run started, and failed only for lack of a server
        assert "Every request to" in done.stderr
    assert "not found" not in done.stderr and "\n  ERROR: " not in done.stderr


@pytest.mark.parametrize("option", INPUTS)
def test_a_file_that_cannot_be_read_is_a_usage_error(tmp_path, option):
    locked = tmp_path / "locked.json"
    locked.write_text(INPUTS[option][1])
    locked.chmod(0)
    folder = tmp_path / "folder.json"
    folder.mkdir()
    for path, reason in ((locked, "Permission denied"), (folder, "Is a directory")):
        if path is locked and os.geteuid() == 0:
            continue  # root can read it
        done = _run(tmp_path, option, path.name)
        assert done.returncode == 64, (path, done)
        assert "Traceback" not in done.stderr
        assert reason in done.stderr.splitlines()[-1]
        assert path.name in done.stderr.splitlines()[-1]


@pytest.mark.parametrize("option", [name for name in INPUTS if name != "-p"])
def test_a_byte_order_mark_is_ignored(tmp_path, option):
    name = "bom.csv" if option == "--data" else "bom.json"
    (tmp_path / name).write_text("\ufeff" + INPUTS[option][1], encoding="utf-8")
    done = _run(tmp_path, option, name)
    _assert_content_was_used(option, done)


@pytest.mark.skipif(not os.path.isdir("/dev/fd"), reason="needs /dev/fd")
@pytest.mark.parametrize("option", INPUTS)
def test_a_pipe_works_like_a_file(tmp_path, option):
    read_end, write_end = os.pipe()
    try:
        os.write(write_end, INPUTS[option][1].encode())
        os.close(write_end)
        done = _run(tmp_path, option, f"/dev/fd/{read_end}", pass_fds=[read_end])
    finally:
        os.close(read_end)
    _assert_content_was_used(option, done)
    if option == "--baseline":
        assert "BASELINE COMPARISON" in done.stdout


def test_a_post_file_is_sent_byte_for_byte(tmp_path):
    content = b"\xef\xbb\xbfa\r\n\x00\xff"
    (tmp_path / "body.bin").write_bytes(content)
    parser = _build_parser()
    args = parser.parse_args([URL, "-p", str(tmp_path / "body.bin")])
    assert _resolve_body(parser, args) == content


def test_loaders_keep_their_error_types(tmp_path):
    missing = str(tmp_path / "missing.json")
    for load in (load_url_file, load_scenario, parse_har):
        with pytest.raises(FileNotFoundError, match="file not found: "):
            load(missing)
        with pytest.raises(IsADirectoryError, match="file .*: cannot be read: "):
            load(str(tmp_path))
    with pytest.raises(ValueError, match="data set 'u': file not found: "):
        load_feeder("u", missing)


def test_text_that_is_not_utf8_is_refused_by_name(tmp_path):
    (tmp_path / "latin.txt").write_bytes(b"http://h/\xe9\n")
    with pytest.raises(ValueError, match="URL file .*latin.txt: not UTF-8 text"):
        load_url_file(str(tmp_path / "latin.txt"))


def test_a_mistyped_spec_url_does_not_show_its_password(tmp_path):
    done = _run(tmp_path, "openapi-import", "//user:hunter2@host/spec.json")
    assert done.returncode == 64
    assert "hunter2" not in done.stderr
