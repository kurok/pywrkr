"""Request-count runs validate unique feeder capacity before sending traffic."""

import json
import tempfile
from pathlib import Path

from aiohttp import web
from aiohttp.test_utils import AioHTTPTestCase

import pywrkr


class TestUniqueFeederCapacity(AioHTTPTestCase):
    async def get_application(self):
        self.paths = []

        async def record(request):
            self.paths.append(request.path)
            return web.Response()

        app = web.Application()
        app.router.add_get("/{id}", record)
        return app

    def scenario(self, rows):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            (path / "users.csv").write_text("id\n" + "\n".join(rows) + "\n")
            config = path / "unique.json"
            config.write_text(
                json.dumps(
                    {
                        "data": {"users": {"file": "users.csv", "strategy": "unique"}},
                        "steps": [{"path": "/${users.id}"}],
                        "think_time": 0,
                    }
                )
            )
            return pywrkr.load_scenario(config)

    async def test_undersized_feeder_sends_nothing(self):
        with self.assertRaisesRegex(ValueError, "needs at least 3"):
            await pywrkr.arun(
                str(self.server.make_url("/")),
                scenario=self.scenario(["123"]),
                connections=1,
                num_requests=3,
                duration=None,
            )
        self.assertEqual(self.paths, [])

    async def test_a_ready_made_config_is_checked_too(self):
        # A duration run needs one row per virtual user, here three.
        config = pywrkr.Config(
            url=str(self.server.make_url("/")),
            scenario=self.scenario(["123", "456"]),
            connections=3,
            duration=1.0,
        )
        with self.assertRaisesRegex(ValueError, "needs at least 3"):
            await pywrkr.arun(config)
        self.assertEqual(self.paths, [])

    async def test_exactly_sufficient_feeder_completes_requested_count(self):
        result = await pywrkr.arun(
            str(self.server.make_url("/")),
            scenario=self.scenario(["123", "456", "789"]),
            connections=1,
            num_requests=3,
            duration=None,
        )
        self.assertEqual(result.total_requests, 3)
        self.assertCountEqual(self.paths, ["/123", "/456", "/789"])
