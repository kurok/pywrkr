from aiohttp import web
from aiohttp.test_utils import AioHTTPTestCase

import pywrkr


class TestRateBudgetWindow(AioHTTPTestCase):
    async def get_application(self):
        async def fast(request):
            return web.Response(text="ok")

        app = web.Application()
        app.router.add_get("/", fast)
        return app

    async def test_count_wins_before_default_duration(self):
        result = await pywrkr.arun(
            str(self.server.make_url("/")),
            connections=1,
            num_requests=2,
            rate=5,
            fail_on_rate=90,
        )
        verdict = result.to_dict()["rate_verdict"]
        self.assertEqual(result.total_requests, 2)
        self.assertEqual(verdict["window_sec"], 0.4)
        self.assertEqual(verdict["achieved_rps"], 5)
        self.assertFalse(verdict["floor_failed"])
        self.assertEqual(result.exit_code, 0)

    async def test_deadline_wins_before_count(self):
        result = await pywrkr.arun(
            str(self.server.make_url("/")),
            connections=1,
            num_requests=10,
            duration=0.3,
            rate=5,
            fail_on_rate=90,
        )
        verdict = result.to_dict()["rate_verdict"]
        self.assertEqual(result.total_requests, 2)
        self.assertEqual(verdict["window_sec"], 0.3)
        self.assertFalse(verdict["floor_failed"])
        self.assertEqual(result.exit_code, 0)
