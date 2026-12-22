"""A target must not be able to fill the error breakdown with status codes (#542)."""

import asyncio
import io

import aiohttp
import pytest
from aiohttp import web

from pywrkr.assertions import StepAssertions, evaluate_assertions
from pywrkr.backends import BackendResponse
from pywrkr.config import (
    BenchmarkConfig,
    CappedErrorDict,
    DeclaredLengths,
    WorkerStats,
    merge_stats,
)
from pywrkr.distributed import _deserialize_stats, _serialize_stats
from pywrkr.reporting import generate_gatling_html_report, print_results
from pywrkr.websockets import WsStats, _error_name, _record_handshake_failure
from pywrkr.workers import _execute_request, run_benchmark


class _Session:
    """Answers each request with the next status; None raises a reset."""

    def __init__(self, statuses):
        self._statuses = iter(statuses)

    async def send(self, *args, **kwargs):
        status = next(self._statuses)
        if status is None:
            raise ConnectionResetError
        return BackendResponse(status=status, body=b"", headers={}, http_version="2")


async def _drive(statuses, stats, assertions=None):
    session = _Session(statuses)
    config = BenchmarkConfig(url="http://127.0.0.1/")
    for _ in statuses:
        await _execute_request(
            session,
            "GET",
            config.url,
            {},
            None,
            False,
            1,
            stats,
            config,
            None,
            DeclaredLengths(),
            transport_errors=(ConnectionResetError,),
            assertions=assertions,
        )


def _handshake_error(status):
    return aiohttp.WSServerHandshakeError(None, (), status=status, message="no")


def _status_codes_in(stats):
    return sum(stats.status_codes.values())


def test_unregistered_codes_leave_room_for_a_later_error():
    stats = WorkerStats(error_types=CappedErrorDict(max_keys=100))
    codes = [code for code in range(100, 1000) if code != 503]
    asyncio.run(_drive(codes + [503, None], stats))

    assert stats.error_types["HTTP 503"] == 1
    assert stats.error_types["ConnectionResetError"] == 1
    assert "[other errors]" not in stats.error_types


def test_every_three_digit_code_gives_a_fixed_set_of_keys():
    stats = WorkerStats()
    asyncio.run(_drive(list(range(400, 1000)), stats))

    grouped = {k for k in stats.error_types if "unregistered" in k or k == "HTTP other"}
    assert grouped == {"HTTP 4xx (unregistered)", "HTTP 5xx (unregistered)", "HTTP other"}
    assert stats.error_types["HTTP 404"] == 1
    assert stats.error_types["HTTP 500"] == 1
    assert sum(stats.error_types.values()) == stats.errors == 600
    # status_codes is not capped by the error breakdown and keeps each code.
    assert stats.status_codes[522] == 1
    assert stats.status_codes[999] == 1


def test_codes_outside_three_digits_share_one_status_counter():
    # The HTTP/2 client passes on any integer in :status.
    stats = WorkerStats()
    asyncio.run(_drive([200000, 999999999, -5, 7, 1000], stats))

    assert stats.status_codes == {0: 5}
    assert set(stats.error_types) == {"HTTP other"}
    assert _status_codes_in(stats) == 5


async def _run_against(codes):
    sent = iter(codes)

    async def handler(request):
        return web.Response(status=next(sent, 502))

    app = web.Application()
    app.router.add_get("/", handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    try:
        port = runner.addresses[0][1]
        config = BenchmarkConfig(
            url=f"http://127.0.0.1:{port}/",
            connections=1,
            duration=None,
            num_requests=len(codes) + 1,
            _quiet=True,
        )
        stats, _ = await run_benchmark(config)
    finally:
        await runner.cleanup()
    return stats


def test_real_server_with_unregistered_codes():
    stats = asyncio.run(_run_against(list(range(520, 600))))

    assert dict(stats.error_types) == {"HTTP 5xx (unregistered)": 80, "HTTP 502": 1}


@pytest.mark.parametrize(
    "status, label",
    [(404, "404"), (599, "5xx (unregistered)"), (299, "2xx (unregistered)"), (999, "other")],
)
def test_assertion_and_websocket_keys(status, label):
    failures = evaluate_assertions(StepAssertions(status=201), status, b"", {}, 0.0)
    assert [f.key for f in failures] == [f"AssertStatus: expected 201, got {label}"]
    # The exact code still reaches the log.
    assert str(status) in failures[0].message

    stats = WorkerStats()
    _record_handshake_failure(_handshake_error(status), stats, WsStats())
    assert dict(stats.error_types) == {f"ws_handshake_{label}": 1}
    assert stats.status_codes == {status: 1}

    assert _error_name(_handshake_error(status)) == f"WSHandshake {label}"


def test_worker_keys_are_grouped_before_the_cap():
    payload = _serialize_stats(WorkerStats())
    errors = {}
    for code in range(400, 1000):
        errors[f"HTTP {code}"] = 1
        errors[f"ws_handshake_{code}"] = 1
        errors[f"WSHandshake {code}"] = 1
        errors[f"AssertStatus: expected 200, got {code}"] = 1
    errors["HTTP " + "9" * 5000] = 1
    errors["TimeoutError"] = 3
    errors["ws_handshake_timeout"] = 2
    payload["error_types"] = errors
    payload["status_codes"] = {"0": 4, "522": 1}

    stats = _deserialize_stats(payload)
    merged = merge_stats([stats, _deserialize_stats(payload)])

    assert merged.error_types["TimeoutError"] == 6
    assert merged.error_types["ws_handshake_timeout"] == 4
    assert merged.error_types["HTTP 404"] == 2
    assert "[other errors]" not in merged.error_types
    assert merged.error_types["HTTP 5xx (unregistered)"] > 2
    assert {k for k in merged.error_types if k.startswith("HTTP ")} >= {"HTTP other"}
    assert not {k for k in merged.error_types if k.startswith("HTTP ")} & {
        "HTTP 522",
        "HTTP 999",
    }
    assert sum(merged.error_types.values()) == 2 * sum(errors.values())
    assert merged.status_codes == {0: 8, 522: 2}


def test_worker_cap_applies_to_new_keys():
    payload = _serialize_stats(WorkerStats())
    payload["error_types"] = {f"Error{i}": 1 for i in range(1500)}

    stats = _deserialize_stats(payload)

    assert len(stats.error_types) == 1001
    assert stats.error_types["[other errors]"] == 500


def test_reports_name_the_shared_counter():
    stats = WorkerStats(total_requests=3, errors=2)
    stats.status_codes.update({0: 2, 200: 1})
    stats.error_types["HTTP other"] = 2
    stats.latencies.append(0.01)
    config = BenchmarkConfig(url="http://127.0.0.1/")

    out = io.StringIO()
    print_results(stats, 1.0, 1, 0.0, config, file=out)
    html = generate_gatling_html_report(stats, 1.0, 1, config)

    assert "other:          2" in out.getvalue()
    assert "<title>other: 2" in html
    assert "HTTP other" in html


def test_registered_keys_are_unchanged():
    for status in (302, 401, 429, 500, 504):
        stats = WorkerStats()
        _record_handshake_failure(_handshake_error(status), stats, WsStats())
        assert dict(stats.error_types) == {f"ws_handshake_{status}": 1}
        assert _error_name(_handshake_error(status)) == f"WSHandshake {status}"
