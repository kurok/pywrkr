"""--verify-length compares the responses of all workers of a cluster (#661)."""

from __future__ import annotations

import asyncio
import itertools
import json
import socket

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer as Server

from pywrkr import distributed
from pywrkr.config import (
    BenchmarkConfig,
    DeclaredLengths,
    Scenario,
    ScenarioStep,
    WorkerStats,
    merge_stats,
)
from pywrkr.distributed import _deserialize_stats, _serialize_stats, run_master, run_worker_node


def _cluster(bodies, tmp_path, *, workers=2, **options) -> dict:
    """One request per worker; the server returns *bodies* in turn. Returns the JSON report."""
    output = tmp_path / "cluster.json"

    async def go():
        replies = itertools.cycle(bodies)

        async def handle(request):
            return web.Response(body=next(replies))

        app = web.Application()
        app.router.add_get("/{path:.*}", handle)
        async with Server(app) as server:
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                port = sock.getsockname()[1]
            config = BenchmarkConfig(
                url=str(server.make_url("/")),
                connections=1,
                json_output=str(output),
                verify_content_length=True,
                **{"duration": None, "num_requests": workers, **options},
            )
            ready = asyncio.Event()
            master = asyncio.create_task(
                run_master(config, "127.0.0.1", port, workers, ready=ready)
            )
            await asyncio.wait_for(ready.wait(), timeout=5)
            nodes = [run_worker_node("127.0.0.1", port) for _ in range(workers)]
            await asyncio.wait_for(asyncio.gather(master, *nodes), timeout=20)

    asyncio.run(go())
    return json.loads(output.read_text())


@pytest.mark.parametrize(
    ("bodies", "errors"), [((b"x", b"xx"), 1), ((b"x", b"x"), 0)], ids=["differ", "identical"]
)
def test_one_request_per_node(tmp_path, bodies, errors):
    report = _cluster(bodies, tmp_path)
    assert (report["total_requests"], report["content_length_errors"]) == (2, errors)


@pytest.mark.parametrize(("bodies", "errors"), [((b"x", b"xx"), 1), ((b"x",), 0)])
def test_scenario_steps_are_compared_across_nodes(tmp_path, bodies, errors):
    scenario = Scenario(steps=[ScenarioStep(path="/a")])
    assert _cluster(bodies, tmp_path, scenario=scenario)["content_length_errors"] == errors


def test_user_mode_sends_its_lengths_too(tmp_path):
    options = {"duration": 0.5, "num_requests": None, "users": 1, "think_time": 60}
    assert _cluster((b"x", b"xx"), tmp_path, **options)["content_length_errors"] == 1


def _node(*lengths: int, target=("GET", "/")) -> WorkerStats:
    """The stats of a node, after the wire, that saw *lengths* in this order."""
    seen = DeclaredLengths()
    errors = sum(not seen.matches(length) for length in lengths)
    stats = WorkerStats(
        total_requests=len(lengths), content_length_errors=errors, declared_lengths={target: seen}
    )
    return _deserialize_stats(json.loads(json.dumps(_serialize_stats(stats))))


def test_the_merge_counts_against_the_first_reference():
    def errors(*nodes):
        return merge_stats(list(nodes)).content_length_errors

    # As one process that saw 1, 1, 2 and then 2, 2, 1, 3: every length but 1.
    assert errors(_node(1, 1, 2), _node(2, 2, 1, 3)) == 4
    # A node without a response has no reference to offer.
    assert errors(_node(), _node(5), _node(5, 6)) == 1
    # Different targets may have different lengths.
    assert errors(_node(1), _node(2, target=("GET", "/b")), _node(3, target=("HEAD", "/"))) == 0
    # The own count of a node that sent no lengths still stands.
    assert errors(_node(1), WorkerStats(content_length_errors=3)) == 3


def test_many_lengths_stay_bounded():
    limit = DeclaredLengths.MAX_VALUES
    node = _node(*range(limit + 50))
    assert len(node.declared_lengths["GET", "/"].counts) == limit
    assert node.content_length_errors == limit + 49
    assert merge_stats([_node(0), node]).content_length_errors == limit + 49


@pytest.mark.parametrize(
    "bad",
    [
        5,
        [["GET", "/"]],
        [["GET", 1, []]],
        [["GET", "/", [[1]]]],
        [["GET", "/", [[1.5, 1]]]],
        [["GET", "/", [[True, 1]]]],
        [["GET", "/", [[1, -1]]]],
        [["GET", "/", [[1, 1], [1, 1]]]],
        [["GET", "/", []], ["GET", "/", []]],
        [["GET", "/", [[n, 0] for n in range(DeclaredLengths.MAX_VALUES + 1)]]],
        # More mismatches than the node counted: they would cancel those of others.
        [["GET", "/", [[1, 1], [2, 9]]]],
    ],
)
def test_a_malformed_payload_is_refused(bad):
    data = {**_serialize_stats(WorkerStats(total_requests=2)), "declared_lengths": bad}
    with pytest.raises(ValueError, match="declared_lengths"):
        _deserialize_stats(data)


def test_a_worker_that_sends_no_lengths_is_reported(tmp_path, monkeypatch, caplog):
    def older(stats):
        data = _serialize_stats(stats)
        del data["declared_lengths"]
        return data

    monkeypatch.setattr(distributed, "_serialize_stats", older)
    report = _cluster((b"x", b"xx"), tmp_path)
    assert report["content_length_errors"] == 0
    assert "--verify-length cannot compare" in caplog.text
