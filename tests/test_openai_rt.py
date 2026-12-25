"""Run: uv run --with aiohttp --with numpy python -m unittest discover tests"""
import asyncio
import base64
import importlib.util
import json
import pathlib
import types
import unittest

import aiohttp

_spec = importlib.util.spec_from_file_location(
    "openai_rt", pathlib.Path(__file__).parents[1] / "custom_components/rtbridge/openai_rt.py")
rt = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(rt)


class FakeWs:
    closed = False

    def __init__(self):
        self.q, self.sent = asyncio.Queue(), []

    async def send_str(self, s):
        self.sent.append(json.loads(s))

    def __aiter__(self):
        return self

    async def __anext__(self):
        return types.SimpleNamespace(type=aiohttp.WSMsgType.TEXT, data=json.dumps(await self.q.get()))


class DropReplyTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.audio, self.tools = [], []

        async def tool(name, call_id, args):
            self.tools.append(name)
            return {"ok": True}
        self.s = rt.RealtimeSession(None, "k", model="m", voice="v", instructions="", tools=[],
                                    on_audio=self.audio.append, on_audio_done=lambda: None,
                                    on_speech_started=lambda i: None, on_tool=tool)
        self.s.ws = self.ws = FakeWs()
        self.task = asyncio.create_task(self.s._recv())

    async def asyncTearDown(self):
        self.task.cancel()

    async def ev(self, type_, **kw):
        self.ws.q.put_nowait({"type": type_, **kw})
        for _ in range(5):
            await asyncio.sleep(0)

    async def utterance(self, item):
        await self.ev("input_audio_buffer.speech_started", item_id=item)
        await self.ev("input_audio_buffer.speech_stopped", item_id=item)

    async def response(self, rid, tool=None):
        await self.ev("response.created", response={"id": rid})
        await self.ev("response.output_audio.delta", response_id=rid, delta=base64.b64encode(rid.encode()).decode())
        if tool:
            await self.ev("response.function_call_arguments.done", response_id=rid, name=tool, call_id="c", arguments="{}")

    async def done(self, rid):
        await self.ev("response.done", response={"id": rid, "status": "completed"})

    async def test_answer_in_progress(self):
        await self.utterance("i1")
        await self.response("r1")
        self.assertTrue(self.s.drop_reply("i1", forget=True))
        await self.ev("response.output_audio.delta", response_id="r1", delta="AAAA")
        await self.ev("response.function_call_arguments.done", response_id="r1", name="x", call_id="c", arguments="{}")
        await self.done("r1")
        self.assertEqual((self.audio, self.tools, self.s.response_active), ([b"r1"], [], False))
        self.assertEqual([m["type"] for m in self.ws.sent], ["conversation.item.delete", "response.cancel"])
        await self.utterance("i2")
        await self.response("r2")
        self.assertEqual(self.audio, [b"r1", b"r2"])

    async def test_answer_already_complete(self):
        await self.utterance("i1")
        await self.response("r1")
        await self.done("r1")
        self.assertTrue(self.s.drop_reply("i1"))
        self.assertEqual(self.ws.sent, [])                  # nothing to cancel: that was an error in the log

    async def test_answer_not_started_yet(self):
        await self.utterance("i1")
        self.assertFalse(self.s.drop_reply("i1"))
        await self.response("r1")
        await self.done("r1")
        self.assertEqual(self.audio, [])
        await self.utterance("i2")
        await self.response("r2")
        self.assertEqual(self.audio, [b"r2"])

    async def test_newer_speech_is_not_affected(self):
        await self.utterance("i1")
        await self.utterance("i2")
        self.assertFalse(self.s.drop_reply("i1"))
        await self.response("r2")
        self.assertEqual(self.audio, [b"r2"])

    async def test_confirmation_after_a_tool_is_kept(self):
        await self.utterance("i1")
        await self.response("r1", tool="light")
        await self.done("r1")
        await self.response("r2")                           # «Готово», requested by us
        self.assertFalse(self.s.drop_reply("i1"))
        self.assertEqual((self.audio, self.tools), ([b"r1", b"r2"], ["light"]))

    async def test_what_it_is_saying(self):
        await self.response("r1")
        for word in ("Скажи ", "«стоп»."):
            await self.ev("response.output_audio_transcript.delta", response_id="r1", delta=word)
        self.assertEqual(self.s.saying, "Скажи «стоп».")
        await self.response("r2")
        self.assertEqual(self.s.saying, "")


if __name__ == "__main__":
    unittest.main()
