import json
import unittest

from aiohttp.test_utils import TestClient, TestServer

from nightwatch.llm import RuleCompiler
from nightwatch.server import create_app
from tools.benchmark import benchmark
from tools.replay import FIXTURE, replay


class HttpTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.client = TestClient(TestServer(create_app(RuleCompiler())))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)
        self.url = str(self.client.make_url("/")).rstrip("/")

    async def test_official_wave_and_burst(self):
        self.assertEqual(await replay(self.url, json.loads(FIXTURE.read_text()), "S-014"), 7)
        await benchmark(self.url)

    async def test_health_and_invalid_bodies(self):
        async with self.client.get("/health") as reply:
            self.assertEqual((reply.status, await reply.json()), (200, {"status": "ok"}))
        for path in ("/docs", "/openapi.json"):
            async with self.client.get(path) as reply:
                self.assertEqual(reply.status, 404)
        for raw in (b"broken", b"[]", b'{"seq":NaN}', b'null', b'\xff'):
            with self.subTest(body=raw):
                async with self.client.post("/decide", data=raw) as reply:
                    self.assertEqual((reply.status, await reply.json()), (400, {"error": "MALFORMED_JSON"}))
