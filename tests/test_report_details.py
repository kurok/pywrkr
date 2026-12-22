"""Details that reports and imports used to lose (#556, #569, #571, #572, #573)."""

from __future__ import annotations

import asyncio
import contextlib
import io
import json
import logging
import os
import socket
import tempfile
import unittest
from unittest.mock import patch

from aiohttp import WSMsgType, web

from pywrkr.compare import compare_results, parse_fail_on
from pywrkr.config import BenchmarkConfig, Scenario, ScenarioStep, WorkerStats, WsStats
from pywrkr.distributed import (
    _deserialize_stats,
    _recv_msg,
    _send_msg,
    _serialize_stats,
    run_master,
    run_worker_node,
)
from pywrkr.har_import import convert_har
from pywrkr.main import main
from pywrkr.reporting import parse_threshold, print_results


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class TestHarUserInfoWarning(unittest.TestCase):
    def _convert(self, url: str, output_format: str):
        har = {
            "log": {
                "entries": [
                    {
                        "request": {"method": "GET", "url": url, "headers": []},
                        "response": {"status": 200},
                    }
                ]
            }
        }
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "a.har")
            with open(path, "w", encoding="utf-8") as f:
                json.dump(har, f)
            # The marker lets assertLogs pass when the import logs nothing.
            with self.assertLogs("pywrkr.har_import", "DEBUG") as logs:
                logging.getLogger("pywrkr.har_import").debug("marker")
                content = convert_har(path, output_format=output_format)
        return content, "\n".join(logs.output)

    def test_warns_in_both_formats_without_the_value(self):
        for output_format in ("scenario", "url-file"):
            with self.subTest(output_format):
                content, logs = self._convert("http://someuser:sekret@127.0.0.1/x", output_format)
                self.assertIn("user info", logs)
                self.assertNotIn("sekret", logs)
                self.assertNotIn("someuser", logs)
                self.assertIn("someuser:sekret@127.0.0.1", content)

    def test_quiet_without_user_info(self):
        _, logs = self._convert("http://127.0.0.1/x?a=b@c", "scenario")
        self.assertNotIn("user info", logs)


class TestHtmlTableShowsRunState(unittest.TestCase):
    def test_export_errors_and_interrupted(self):
        config = BenchmarkConfig(url="http://127.0.0.1/", duration=1.0, html_output=True)
        errors = [{"exporter": "prometheus", "endpoint": "http://h", "error": "<refused>"}]
        out = io.StringIO()
        print_results(
            WorkerStats(),
            1.0,
            1,
            0.0,
            config,
            file=out,
            export_errors=errors,
            interrupted=True,
        )
        table = out.getvalue()
        self.assertIn("<tr><td>interrupted</td><td>True</td></tr>", table)
        row = next(x for x in table.splitlines() if x.startswith("<tr><td>export_errors<"))
        self.assertIn("prometheus", row)
        self.assertIn("&lt;refused&gt;", row)


class TestSummaryOutputPath(unittest.TestCase):
    def _run(self, *extra: str) -> tuple[int, str]:
        with tempfile.TemporaryDirectory() as tmp:
            results = os.path.join(tmp, "r.json")
            with open(results, "w", encoding="utf-8") as f:
                json.dump({"total_requests": 1, "total_errors": 0}, f)
            argv = ["pywrkr", "summary", results, *[a.format(tmp=tmp) for a in extra]]
            err = io.StringIO()
            with patch("sys.argv", argv), contextlib.redirect_stderr(err):
                with contextlib.redirect_stdout(io.StringIO()):
                    with self.assertRaises(SystemExit) as caught:
                        main()
        return caught.exception.code, err.getvalue()

    def test_unwritable_paths_exit_64_with_one_line(self):
        for extra in (
            ("-o", "{tmp}/nodir/x.md"),
            ("-o", "{tmp}"),
            ("--github-output", "{tmp}/nodir/o"),
            ("--github-output", "{tmp}"),
        ):
            with self.subTest(extra):
                code, err = self._run(*extra)
                self.assertEqual(code, 64)
                self.assertEqual(len(err.strip().splitlines()), 1, err)
                self.assertIn("cannot write", err)


class TestFailOnStepNames(unittest.TestCase):
    NAMES = ("Step 1: GET /a", "POST /a-b?x=1", "a.b c.json", "checkout")

    def _doc(self, name: str, p95: float) -> dict:
        return {"step_stats": {name: {"p95": p95, "p99.9": p95, "mean": p95, "count": 5}}}

    def test_every_threshold_name_is_accepted(self):
        for name in self.NAMES:
            self.assertEqual(parse_threshold(f"step:{name} p95 < 1s").step, name)
            for expr in (f"step:{name} p95 > +10%", f"step:{name}.p95 > +10%"):
                with self.subTest(expr):
                    rule = parse_fail_on(expr)
                    self.assertEqual(rule.metric, f"step:{name}.p95")
                    report = compare_results(self._doc(name, 1.0), self._doc(name, 2.0), [rule])
                    self.assertTrue(report.verdicts[0].evaluated)
                    self.assertTrue(report.regressed)

    def test_dotted_percentile_and_threshold_field_names(self):
        self.assertEqual(parse_fail_on("step:a b p99.9 > +1ms").metric, "step:a b.p99.9")
        self.assertEqual(parse_fail_on("step:a b avg_latency > +1ms").metric, "step:a b.mean")

    def test_unknown_step_still_fails(self):
        rule = parse_fail_on("step:Step 9: GET /z p95 > +10%")
        doc = self._doc("Step 1: GET /a", 1.0)
        report = compare_results(doc, doc, [rule])
        self.assertFalse(report.verdicts[0].evaluated)
        self.assertTrue(report.regressed)

    def test_malformed_rules_are_still_refused(self):
        for expr in ("step:a b > 1", "step: > 1", "step:a b p95 >= 1", "p95 p99 > 1"):
            with self.subTest(expr), self.assertRaises(ValueError):
                parse_fail_on(expr)


class TestDistributedReport(unittest.IsolatedAsyncioTestCase):
    async def _master(self, config: BenchmarkConfig, worker) -> str:
        port = _free_port()
        ready = asyncio.Event()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            master = asyncio.create_task(
                run_master(config, "127.0.0.1", port, expect_workers=1, ready=ready)
            )
            await asyncio.wait_for(ready.wait(), timeout=10)
            await asyncio.wait_for(worker(port), timeout=20)
            await asyncio.wait_for(master, timeout=20)
        return out.getvalue()

    def _fake_worker(self, stats: dict):
        async def worker(port: int) -> None:
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            await _recv_msg(reader)
            await _send_msg(writer, {"type": "result", "stats": stats, "duration": 1.0})
            writer.close()

        return worker

    async def test_request_count_and_http2_warning(self):
        stats = WorkerStats(total_requests=4)
        stats.http_versions["1.1"] = 4
        config = BenchmarkConfig(
            url="http://127.0.0.1:1", duration=None, num_requests=4, http2=True, read_body=False
        )
        with tempfile.TemporaryDirectory() as tmp:
            config.json_output = os.path.join(tmp, "o.json")
            out = await self._master(config, self._fake_worker(_serialize_stats(stats)))
            with open(config.json_output, encoding="utf-8") as f:
                snapshot = json.load(f)["config"]
        self.assertIn("Mode:              4 requests", out)
        self.assertIn("did not use HTTP/2", out)
        self.assertEqual(snapshot["mode"], "requests")
        self.assertEqual(snapshot["num_requests"], 4)
        self.assertFalse(snapshot["read_body"])

    async def test_websocket_section_from_a_real_worker(self):
        async def echo(request):
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            async for msg in ws:
                if msg.type == WSMsgType.TEXT:
                    await ws.send_str(msg.data)
            return ws

        app = web.Application()
        app.router.add_get("/ws", echo)
        runner = web.AppRunner(app)
        await runner.setup()
        self.addAsyncCleanup(runner.cleanup)
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        target = f"127.0.0.1:{runner.addresses[0][1]}"
        url = f"ws://{target}/ws"
        config = BenchmarkConfig(
            url=f"http://{target}",
            duration=0.3,
            connections=1,
            scenario=Scenario(
                name="w", steps=[ScenarioStep(path=url, name="s", ws=url, send="hi")]
            ),
        )
        with tempfile.TemporaryDirectory() as tmp:
            config.json_output = os.path.join(tmp, "o.json")
            out = await self._master(config, lambda port: run_worker_node("127.0.0.1", port))
            with open(config.json_output, encoding="utf-8") as f:
                result = json.load(f)
        self.assertIn("scenario 'w'", out)
        self.assertGreater(result["websocket"]["messages"]["sent"], 0)
        self.assertEqual(result["websocket"]["latency_metric"], "step")

    async def test_older_worker_leaves_the_section_out(self):
        stats = _serialize_stats(WorkerStats(total_requests=1))
        del stats["ws"]
        config = BenchmarkConfig(url="http://127.0.0.1:1", duration=1.0)
        with tempfile.TemporaryDirectory() as tmp:
            config.json_output = os.path.join(tmp, "o.json")
            await self._master(config, self._fake_worker(stats))
            with open(config.json_output, encoding="utf-8") as f:
                self.assertNotIn("websocket", json.load(f))


class TestWsStatsOnTheWire(unittest.TestCase):
    def _wire(self, **changes) -> dict:
        ws = WsStats(latency_metric="step", primary_metric="steps", messages_sent=3)
        ws.record_close(1000)
        ws.handshake_latencies.append(0.1)
        ws.rtt_latencies.append(0.2)
        data = json.loads(json.dumps(_serialize_stats(WorkerStats(ws=ws))))
        data["ws"].update(changes)
        return data

    def test_round_trip(self):
        ws = _deserialize_stats(self._wire()).ws
        self.assertEqual(ws.messages_sent, 3)
        self.assertEqual(ws.close_codes, {"1000": 1})
        self.assertEqual(list(ws.handshake_latencies), [0.1])
        self.assertEqual(list(ws.rtt_latencies), [0.2])
        self.assertEqual((ws.latency_metric, ws.primary_metric), ("step", "steps"))

    def test_absent_or_null(self):
        self.assertIsNone(_deserialize_stats({}).ws)
        self.assertIsNone(_deserialize_stats({"ws": None}).ws)

    def test_hostile_values_are_refused(self):
        for changes in (
            {"messages_sent": -1},
            {"messages_sent": "3"},
            {"bytes_sent": float("inf")},
            {"reconnects": 10**400},
            {"latency_metric": "<b>"},
            {"primary_metric": []},
            {"close_codes": {"<b>": 1}},
            {"close_codes": {"70000": 1}},
            {"close_codes": {"01000": 1}},
            {"close_codes": {"1000": float("nan")}},
            {"close_codes": []},
            {"rtt_latencies": [float("nan")]},
            {"rtt_latencies": "x"},
            {"rtt_latencies_total_seen": 10**9},
        ):
            with self.subTest(changes), self.assertRaises(ValueError):
                _deserialize_stats(self._wire(**changes))
        with self.assertRaises(ValueError):
            _deserialize_stats({"ws": []})


if __name__ == "__main__":
    unittest.main()
