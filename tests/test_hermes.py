"""Hand-off delivery against real sockets. Run: uv run --with aiohttp python -m unittest discover tests"""
import asyncio
import importlib.util
import logging
import pathlib
import unittest

import aiohttp
from aiohttp import web

_spec = importlib.util.spec_from_file_location(
    "hermes", pathlib.Path(__file__).parents[1] / "custom_components/rtbridge/hermes.py")
hermes = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(hermes)
logging.disable(logging.CRITICAL)
DELAYS = (0.01, 0.01)


class Wrapped(Exception):
    """Stands in for HomeAssistantError."""


class DeliverTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.hits, self.replies = 0, []

        async def hook(request):
            self.hits += 1
            reply = self.replies.pop(0) if self.replies else 200
            if reply == "hang":
                await asyncio.sleep(1)
            if reply == "drop":
                request.transport.close()
            return web.json_response({}, status=reply if isinstance(reply, int) else 200)

        app = web.Application()
        app.router.add_post("/", hook)
        self.runner = web.AppRunner(app, shutdown_timeout=0.1)
        await self.runner.setup()
        site = web.TCPSite(self.runner, "127.0.0.1", 0)
        await site.start()
        self.url = f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}/"
        self.http = aiohttp.ClientSession()
        self.calls = 0

    async def asyncTearDown(self):
        await self.http.close()
        await self.runner.cleanup()

    async def call(self, url=None):
        """Same contract as rest_command: HTTP errors are returned, aiohttp errors are wrapped."""
        self.calls += 1
        try:
            async with self.http.post(url or self.url) as r:
                return {"status": r.status, "content": await r.json()}
        except (TimeoutError, aiohttp.ClientError) as e:
            raise Wrapped("Client error") from e

    async def run_deliver(self, call=None, timeout=0.3):
        return await hermes.deliver(call or self.call, DELAYS, 5, timeout)

    async def test_delivered_once(self):
        self.assertEqual(await self.run_deliver(), hermes.DELIVERED)
        self.assertEqual(self.hits, 1)

    async def test_no_connection_is_retried_then_failed(self):
        self.assertEqual(await self.run_deliver(lambda: self.call("http://nope.invalid/"), 5), hermes.FAILED)
        self.assertEqual(self.calls, 3)

    async def test_dns_failure_recovers(self):
        def call():
            return self.call("http://nope.invalid/" if self.calls == 0 else None)
        self.assertEqual(await self.run_deliver(call, 5), hermes.DELIVERED)
        self.assertEqual((self.calls, self.hits), (2, 1))

    async def test_503_is_retried(self):
        self.replies = [503]
        self.assertEqual(await self.run_deliver(), hermes.DELIVERED)
        self.assertEqual(self.hits, 2)

    async def test_rejected_is_not_success_and_not_retried(self):
        for status in (401, 404, 500):
            self.hits, self.replies = 0, [status]
            self.assertEqual(await self.run_deliver(), hermes.FAILED)
            self.assertEqual(self.hits, 1)

    async def test_ambiguous_is_not_resent(self):
        for reply in ("hang", "drop"):
            self.hits, self.replies = 0, [reply]
            self.assertEqual(await self.run_deliver(), hermes.UNCONFIRMED)
            self.assertEqual(self.hits, 1)

    async def test_budget_stops_retries(self):
        out = await hermes.deliver(lambda: self.call("http://nope.invalid/"), (10,), 5)
        self.assertEqual((out, self.calls), (hermes.FAILED, 1))


if __name__ == "__main__":
    unittest.main()
