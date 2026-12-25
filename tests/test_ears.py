"""The recogniser on the Pi as the bridge uses it. Run: uv run --with aiohttp --with numpy python -m unittest discover tests"""
import asyncio
import importlib.util
import logging
import pathlib
import types
import unittest
import unittest.mock

import numpy as np
from aiohttp import ClientSession, web

logging.disable(logging.CRITICAL)
_spec = importlib.util.spec_from_file_location(
    "ears", pathlib.Path(__file__).parents[1] / "custom_components/rtbridge/ears.py")
ears = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ears)

LOUD = (np.sin(np.arange(512)) * 3000).astype(np.int16).tobytes()      # 32 ms, like the device sends
SILENT = bytes(1024)


class HearTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        async def answer(request):
            self.got = (await request.read(), request.query.getall("phrase", []))
            return web.json_response(self.reply, status=self.status)
        self.reply, self.status = {"text": "стоп"}, 200
        app = web.Application()
        app.router.add_post("/hear", answer)
        self.runner = web.AppRunner(app)
        await self.runner.setup()
        await web.TCPSite(self.runner, "127.0.0.1", 0).start()
        self.url = "http://127.0.0.1:%d" % self.runner.addresses[0][1]

    async def asyncTearDown(self):
        await self.runner.cleanup()

    async def test_request(self):
        async with ClientSession() as http:
            self.assertEqual(await ears.hear(http, self.url, b"pcm", ("солнце мое", "сонце мое")), {"text": "стоп"})
        self.assertEqual(self.got, (b"pcm", ["солнце мое", "сонце мое"]))

    async def test_no_model_there(self):
        self.reply, self.status = {"error": "no speech model"}, 503
        async with ClientSession() as http:
            with self.assertRaisesRegex(RuntimeError, "no speech model"):
                await ears.hear(http, self.url, b"pcm")


class WakeCostTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.costs = {48000: 0.0, 64000: 0.0}
        self.asked = []

    async def ask(self, pcm, phrases):
        self.asked.append(len(pcm))
        return {"text": f"{len(pcm)}", "cost": {phrases[0]: self.costs[len(pcm)], phrases[1]: 99.0}}

    def clip(self, sec=2.56):
        return types.SimpleNamespace(count=80, tail=lambda s: bytes(int(s * 32000)) if s <= sec else None)

    async def test_real(self):
        self.assertEqual(await ears.wake_cost(self.ask, self.clip()), (0.0, "48000"))
        self.assertEqual(self.asked, [48000])                         # sure at once

    async def test_second_look(self):
        self.costs = {48000: 40.0, 64000: 3.0}
        self.assertEqual(await ears.wake_cost(self.ask, self.clip()), (3.0, "64000"))

    async def test_false(self):
        self.costs = {48000: 18.0, 64000: 21.6}
        self.assertEqual(await ears.wake_cost(self.ask, self.clip()), (18.0, "64000"))

    async def test_waits_for_the_clip(self):
        clip = self.clip(0)
        task = asyncio.create_task(ears.wake_cost(self.ask, clip))
        await asyncio.sleep(0.05)
        self.assertEqual(self.asked, [])
        clip.tail = self.clip().tail
        self.assertEqual((await task)[0], 0.0)

    async def test_no_clip(self):
        with unittest.mock.patch.object(ears, "WAKE_CLIP_S", 0.05), self.assertRaises(TimeoutError):
            await ears.wake_cost(self.ask, types.SimpleNamespace(count=0, tail=lambda s: None))


class StopEarTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.asked, self.heard, self.gate, self.broken = [], [], asyncio.Event(), False
        self.gate.set()
        self.ear = ears.StopEar(self.ask, lambda words, dur: self.heard.append((words, dur)))

    async def ask(self, pcm, phrases):
        self.asked.append(pcm)
        await self.gate.wait()
        if self.broken:
            raise RuntimeError("down")
        return {"words": [["стоп", 0.5, 0.9]], "dur": len(pcm) / 32000}

    async def feed(self, seconds, chunk=LOUD):
        for _ in range(round(seconds / 0.032)):
            self.ear.feed(chunk)
            await asyncio.sleep(0)

    async def test_two_seconds_every_0_4(self):
        await self.feed(4.0)
        self.assertEqual(len(self.asked), 9)                          # 13 chunks = 0.416 s
        self.assertEqual(max(map(len, self.asked)), 64000)
        self.assertEqual(self.heard[-1], ([["стоп", 0.5, 0.9]], 2.0))

    async def test_one_request_at_a_time(self):
        self.gate.clear()
        await self.feed(3.0)
        self.assertEqual(len(self.asked), 1)
        self.gate.set()
        await self.feed(0.1)
        self.assertEqual(len(self.asked), 2)
        self.assertEqual(len(self.asked[1]), 64000)                   # nothing said meanwhile is lost

    async def test_silence_is_not_read(self):
        await self.feed(3.0, SILENT)
        self.assertEqual(self.asked, [])

    async def test_gives_up_without_the_service(self):
        self.broken = True
        await self.feed(5.0)
        self.assertEqual(len(self.asked), ears.StopEar.MAX_FAILURES)

    async def test_closed(self):
        self.gate.clear()
        await self.feed(1.0)
        self.ear.close()
        self.gate.set()
        await self.feed(1.0)
        self.assertEqual((len(self.asked), self.heard), (1, []))


if __name__ == "__main__":
    unittest.main()
