"""A conversation from the wake word to its end, with a fake speaker, OpenAI and recogniser.
Run: uv run --with aiohttp --with numpy python -m unittest discover tests"""
import asyncio
import importlib
import importlib.machinery
import logging
import pathlib
import struct
import sys
import tempfile
import time
import types
import unittest
from unittest import mock

import aiohttp  # noqa: F401 - before the bridge, or there would be a second copy of it in the process
import numpy as np

logging.disable(logging.CRITICAL)


class _Stubs:
    """Any homeassistant.* and aioesphomeapi module: importing the bridge needs them, these tests do not."""
    def find_spec(self, name, path=None, target=None):
        if name.split(".")[0] in ("homeassistant", "aioesphomeapi"):
            return importlib.machinery.ModuleSpec(name, self, is_package=True)

    def create_module(self, spec):
        return mock.MagicMock(name=spec.name, __path__=[])

    def exec_module(self, module):
        pass


_pkg = types.ModuleType("rtbridge")
_pkg.__path__ = [str(pathlib.Path(__file__).parents[1] / "custom_components/rtbridge")]
with mock.patch.dict(sys.modules, {"rtbridge": _pkg}), mock.patch.object(sys, "meta_path", [_Stubs(), *sys.meta_path]):
    for _n in [n for n in sys.modules if n.split(".")[0] in ("homeassistant", "aioesphomeapi")]:
        del sys.modules[_n]
    bridge = importlib.import_module("rtbridge.bridge")
    ears = importlib.import_module("rtbridge.ears")

LOUD = (np.sin(np.arange(512)) * 3000).astype(np.int16).tobytes()      # 32 ms
CHUNKS = 80


class FakeOpenAI:
    def __init__(self, *_, on_user_transcript, on_tool, on_agent_transcript, **__):
        self.on_user, self.on_tool, self.on_agent = on_user_transcript, on_tool, on_agent_transcript
        self.ready, self.closed, self.sent = asyncio.Event(), asyncio.Event(), 0
        self.in_speech = self.response_active = self.tool_busy = self.response_own = False
        self.speech_started_at = self.speech_stopped_at = None
        self.last_activity, self.saying = time.monotonic(), ""

    async def connect(self):
        self.ready.set()

    async def close(self):
        self.closed.set()

    async def send_audio(self, pcm):
        self.sent += len(pcm)

    def turn_stuck(self, _):
        return False

    turn_too_long = turn_stuck


class SessionTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        for p in (mock.patch.object(bridge, "RealtimeSession", FakeOpenAI), mock.patch.object(bridge, "ANNOUNCE_S", 0.15),
                  mock.patch.object(ears, "WAKE_CLIP_S", 0.05), mock.patch.object(bridge, "save_wake_clip", self.save_clip),
                  mock.patch.object(bridge.Session, "_spk_identify", mock.AsyncMock())):
            p.start()
            self.addCleanup(p.stop)
        config = tempfile.TemporaryDirectory()
        self.addCleanup(config.cleanup)
        self.events, self.clips, self.asked = [], [], 0
        self.cost, self.words, self.delay, self.down = 0.0, [], 0.0, False
        self.dev = mock.MagicMock(playing=False, idle_since=0.0)
        self.dev.recently_playing.return_value = False

        async def job(f, *a):
            return f(*a)
        hass = mock.MagicMock()
        hass.config.path = lambda *parts: str(pathlib.Path(config.name, *parts))
        hass.bus.async_fire = lambda _, data: self.events.append(data["state"])
        hass.async_add_executor_job = job
        hass.states.async_all.return_value = []
        self.b = types.SimpleNamespace(
            hass=hass, dev=self.dev, hear=self.hear, refused_at=float("-inf"), chime=None, record=True, start_mute=0.0,
            agc=False, stop_test=[], ha_tool=False, greeting=False, api_key="", model="", voice="", instructions="", language="ru",
            eagerness="server", mic_gain=1.0, playback_duck=1.0, idle_timeout=5.0, max_session=600.0, max_turn=20.0,
            turn_stall=2.0, end_after_action=True, last_context=None)

    def save_clip(self, folder, name, pcm, meta):
        self.clips.append((len(pcm), meta["guess"]))

    async def hear(self, pcm, phrases):
        self.asked += 1
        await asyncio.sleep(self.delay)
        if self.down:
            raise RuntimeError("no speech model")
        return {"text": "", "words": self.words, "cost": dict.fromkeys(phrases, self.cost), "dur": len(pcm) / 32000}

    async def wake(self, wake_word="Sun", clip=range(CHUNKS)):
        self.s = bridge.Session(self.b, "", wake_word)
        self.addAsyncCleanup(self.s.end, "test over")
        await self.s.start()
        for i in clip:
            await self.s.on_audio(b"WAKE" + struct.pack("<HH", i, CHUNKS), LOUD)

    async def talk(self, seconds=1.5):
        for _ in range(round(seconds / 0.032)):
            if not self.s.ending:                       # RtBridge._on_audio does the same
                await self.s.on_audio(LOUD, None)
                await asyncio.sleep(0)
        await asyncio.sleep(0.02)

    async def test_real_wake(self):
        await self.wake(clip=())
        await self.talk()
        self.assertEqual((self.events, self.s.oai.sent), ([], 0))      # nothing happens before the verdict …
        for i in (*range(33, CHUNKS), *range(33)):
            await self.s.on_audio(b"WAKE" + struct.pack("<HH", i, CHUNKS), LOUD)
        await asyncio.sleep(0.05)
        self.assertEqual(self.events, ["listening"])
        await self.talk(0.1)
        self.assertGreater(self.s.oai.sent, 1.5 * 48000)               # … and nothing said meanwhile is lost
        await self.s.end("idle")
        self.assertEqual(self.events, ["listening", "idle"])
        self.assertEqual(self.clips, [(CHUNKS * 1024, "true")])

    async def test_false_wake(self):
        self.cost = 18.0
        await self.wake()
        await self.talk()
        self.assertTrue(self.s.ending)
        self.assertEqual((self.events, self.s.oai.sent), ([], 0))      # the TV was not touched, OpenAI heard nothing
        self.dev.session_end.assert_called_once()
        self.assertEqual(self.clips, [(CHUNKS * 1024, "false")])

        await self.wake()                                              # said again at once: a person
        await self.talk()
        self.assertFalse(self.s.ending)
        self.assertEqual(self.events, ["listening"])

    async def test_slow_verdict(self):
        self.cost, self.delay = 18.0, 0.15
        await self.wake()
        await asyncio.sleep(0.2)
        self.assertEqual(self.events, ["listening"])                   # the TV does not wait for the recogniser for ever …
        await asyncio.sleep(0.2)
        self.assertEqual(self.events, ["listening", "idle"])           # … and goes on after its «no»

    async def test_cannot_tell(self):
        for case in ("no service", "no clip", "button"):
            with self.subTest(case):
                self.events.clear()
                self.down = case == "no service"
                await self.wake("" if case == "button" else "Sun", clip=() if case == "no clip" else range(CHUNKS))
                await asyncio.sleep(0.1)
                await self.talk()
                self.assertEqual(self.events, ["listening"])
                self.assertGreater(self.s.oai.sent, 0)

    async def test_stop_whoever_talks(self):
        await self.wake()
        await self.talk()
        self.words = [["сидел", 0.2, 0.5], ["стоп", 0.7, 1.0]]
        await self.talk(0.5)
        self.assertTrue(self.s.ending)
        self.assertTrue(self.s.oai.closed.is_set())
        self.assertEqual(self.events, ["listening", "idle"])

    async def test_our_own_stop(self):
        await self.wake()
        await self.talk()
        self.words = [["скажи", 0.2, 0.5], ["стоп", 0.7, 1.0]]
        self.dev.recently_playing.return_value = True
        self.s.oai.saying = "Если что, просто скажи «стоп»."
        await self.talk(0.5)
        self.assertFalse(self.s.ending)
        self.s.oai.saying = "Сейчас десять градусов."
        await self.talk(0.5)
        self.assertTrue(self.s.ending)

    async def test_the_model_heard_stop(self):
        # 2026-12-25 21:48 UTC: refused, because the transcriber had made something else of it
        await self.wake()
        await self.talk()
        self.s.oai.on_user("Хорошая погода.", "")
        res = await self.s.oai.on_tool("end_conversation", "", {"quote": "Стоп"})
        await asyncio.sleep(0.02)
        self.assertTrue(res["ok"] and self.s.ending)

    async def test_the_model_made_a_farewell_up(self):
        await self.wake()
        await self.talk()
        with mock.patch.object(asyncio, "sleep", mock.AsyncMock()):
            res = await self.s.oai.on_tool("end_conversation", "", {"quote": "Пока"})
        self.assertFalse(res["ok"] or self.s.ending)


if __name__ == "__main__":
    unittest.main()
