"""The reply stream over a real socket. Run: uv run --with aiohttp --with numpy python -m unittest discover tests"""
import asyncio
import importlib
import pathlib
import sys
import types
import unittest
from unittest import mock

from aiohttp import ClientSession, web

_pkg = types.ModuleType("rtbridge")
_pkg.__path__ = [str(pathlib.Path(__file__).parents[1] / "custom_components/rtbridge")]
with mock.patch.dict(sys.modules, {
        "rtbridge": _pkg, "homeassistant": types.ModuleType("homeassistant"),
        "homeassistant.components": types.ModuleType("homeassistant.components"),
        "homeassistant.components.http": types.SimpleNamespace(HomeAssistantView=object),
        "homeassistant.core": types.SimpleNamespace(HomeAssistant=object)}):
    http = importlib.import_module("rtbridge.http")

RATE = 24000
CHUNK = bytes(RATE // 10 * 2)            # 0.1 s


class StreamTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.hass = types.SimpleNamespace(data={})
        app = web.Application()
        app["hass"] = self.hass
        app.router.add_get("/{sid}", lambda r: http.StreamView().get(r, r.match_info["sid"]))
        self.runner = web.AppRunner(app, shutdown_timeout=0.1)
        await self.runner.setup()
        await web.TCPSite(self.runner, "127.0.0.1", 0).start()
        self.url = "http://127.0.0.1:%d/" % self.runner.addresses[0][1]
        self.stream = http.new_stream(self.hass, RATE)

    async def asyncTearDown(self):
        await self.runner.cleanup()

    async def seconds_heard(self):
        async with ClientSession() as c, c.get(self.url + self.stream.id) as r:
            return (len(await r.read()) - 44) / len(CHUNK) / 10

    async def cut(self, complete: bool):
        for _ in range(30):              # 3 s of a reply, generated at once
            self.stream.push(CHUNK)
        if complete:
            self.stream.close()
        heard = asyncio.create_task(self.seconds_heard())
        await asyncio.sleep(0.3)
        self.stream.close(discard=True)
        return await asyncio.wait_for(heard, 0.5)

    async def test_reply_is_spoken_to_the_end(self):
        for _ in range(8):
            self.stream.push(CHUNK)
        self.stream.close()
        self.stream.close()
        self.assertAlmostEqual(await self.seconds_heard(), 0.8)

    async def test_cut_while_it_is_generated(self):
        self.assertLess(await self.cut(complete=False), 1.2)

    async def test_cut_after_it_was_generated_in_full(self):
        self.assertLess(await self.cut(complete=True), 1.2)

    async def test_cut_while_waiting_for_more(self):
        heard = asyncio.create_task(self.seconds_heard())
        await asyncio.sleep(0.1)
        self.stream.close(discard=True)
        self.stream.close(discard=True)
        self.assertEqual(await asyncio.wait_for(heard, 0.5), 0)


if __name__ == "__main__":
    unittest.main()
