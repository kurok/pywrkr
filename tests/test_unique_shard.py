"""Distributed unique feeders must cover partial iterations on each worker."""

import asyncio

import pytest

from pywrkr.distributed import run_master
from pywrkr.main import _build_parser, _parse_and_validate_args


def _parse(tmp_path, requests):
    rows = tmp_path / "rows.csv"
    rows.write_text("id\n1\n2\n3\n")
    flow = tmp_path / "flow.json"
    flow.write_text('{"steps":[{"path":"/a/${users.id}"},{"path":"/b/${users.id}"}]}')
    parser = _build_parser()
    args = parser.parse_args(
        [
            "http://127.0.0.1:8080",
            "--master",
            "--bind",
            "127.0.0.1",
            "--expect-workers",
            "2",
            "-c",
            "1",
            "-n",
            str(requests),
            "--scenario",
            str(flow),
            "--data",
            f"users={rows}",
            "--data-strategy",
            "users=unique",
            "--think-time",
            "0",
        ]
    )
    return _parse_and_validate_args(parser, args)[0]


def test_each_three_request_shard_needs_two_rows(tmp_path, capsys):
    with pytest.raises(SystemExit):
        _parse(tmp_path, 6)
    assert "needs at least 4" in capsys.readouterr().err


def test_uneven_request_split_fits_uneven_rows(tmp_path):
    # Three requests on the first worker, two on the second.
    config = _parse(tmp_path, 5)
    assert config.num_requests == 5


def test_master_checks_capacity_when_called_directly(tmp_path):
    config = _parse(tmp_path, 5)
    config.num_requests = 6
    with pytest.raises(ValueError, match="needs at least 4"):
        asyncio.run(run_master(config, "127.0.0.1", 0, 2, worker_wait_timeout=0.01))
