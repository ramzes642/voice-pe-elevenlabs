"""OpenAI Realtime WebSocket session on aiohttp (HA's client session).

  wss://api.openai.com/v1/realtime?model=…   Authorization: Bearer <key>
  session.update {session:{type:"realtime", instructions, output_modalities:["audio"],
                  audio:{input:{format:{type:"audio/pcm",rate:24000}, turn_detection, transcription},
                         output:{format, voice}}, tools, tool_choice}}
  → input_audio_buffer.append {audio: b64 pcm16@24k}
  ← response.output_audio.delta / .done, response.done, input_audio_buffer.speech_started,
    response.function_call_arguments.done → conversation.item.create(function_call_output)
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import time
from typing import Any, Awaitable, Callable

import aiohttp

log = logging.getLogger(__name__)
RATE = 24000


class RealtimeSession:
    def __init__(self, http: aiohttp.ClientSession, api_key: str, *, model: str, voice: str, instructions: str,
                 tools: list[dict], language: str = "ru", eagerness: str = "auto",
                 on_audio: Callable[[bytes], None], on_audio_done: Callable[[], None],
                 on_speech_started: Callable[[str], None],
                 on_agent_transcript: Callable[[str], None] | None = None,
                 on_user_transcript: Callable[[str, str], None] | None = None,
                 on_tool: Callable[[str, str, dict], Awaitable[dict | str]] | None = None):
        self.http = http
        self.url = f"wss://api.openai.com/v1/realtime?model={model}"
        self.headers = {"Authorization": f"Bearer {api_key}"}
        self.voice, self.instructions, self.tools, self.language, self.eagerness = voice, instructions, tools, language, eagerness
        self.on_audio, self.on_audio_done, self.on_speech_started = on_audio, on_audio_done, on_speech_started
        self.on_agent_transcript, self.on_user_transcript, self.on_tool = on_agent_transcript, on_user_transcript, on_tool
        self.ws: aiohttp.ClientWebSocketResponse | None = None
        self.ready = asyncio.Event()
        self.closed = asyncio.Event()
        self.last_activity = time.monotonic()
        self.speech_stopped_at: float | None = None   # for the stuck-turn watchdog
        self.speech_started_at: float | None = None
        self.response_active = False
        self.in_speech = False
        self.tool_busy = False
        self._speech_item = ""              # the last utterance the VAD heard
        self._response_id = ""              # the last response, and whether we asked for it ourselves
        self.response_own = False          # (after a tool call) or the server made it for an utterance
        self._own_requested = 0
        self.saying = ""                    # the text of that response so far
        self._response_after = ""           # the utterance that response came after
        self._dropped: set[str] = set()     # responses whose audio, text and tool calls are ignored
        self._drop_next = False
        self._sending: set[asyncio.Task] = set()
        self._task: asyncio.Task | None = None

    async def connect(self):
        self.ws = await self.http.ws_connect(self.url, headers=self.headers, max_msg_size=0, heartbeat=20, timeout=15)
        await self.send({"type": "session.update", "session": {
            "type": "realtime",
            "instructions": self.instructions,
            "output_modalities": ["audio"],
            "audio": {
                "input": {"format": {"type": "audio/pcm", "rate": RATE},
                          "turn_detection": ({"type": "server_vad", "threshold": 0.5, "prefix_padding_ms": 400,
                                              "silence_duration_ms": 900, "create_response": True,
                                              "interrupt_response": True} if self.eagerness == "server" else
                                             {"type": "semantic_vad", "eagerness": self.eagerness,
                                              "create_response": True, "interrupt_response": True}),
                          # No server-side noise_reduction: the XMOS already does NS/AEC, and OpenAI's
                          # far_field filter wrecked clean speech (turn cut after 1 s, «Выключи свет на
                          # кухне» heard as «Что же это?»; near_field detected no speech at all).
                          "transcription": {"model": "gpt-4o-transcribe", "language": self.language}},
                "output": {"format": {"type": "audio/pcm", "rate": RATE}, "voice": self.voice},
            },
            "tools": self.tools, "tool_choice": "auto",
        }})
        self._task = asyncio.create_task(self._recv(), name="rtbridge-openai-recv")

    async def close(self):
        if self._task:
            self._task.cancel()
        if self.ws and not self.ws.closed:
            try:
                await self.ws.close()
            except Exception:
                pass
        self.closed.set()

    async def send(self, event: dict):
        if self.ws and not self.ws.closed:
            await self.ws.send_str(json.dumps(event))

    async def send_audio(self, pcm24k: bytes):
        await self.send({"type": "input_audio_buffer.append", "audio": base64.b64encode(pcm24k).decode()})

    async def request_response(self, instructions: str | None = None):
        ev: dict[str, Any] = {"type": "response.create"}
        if instructions:
            ev["response"] = {"instructions": instructions}
        self._own_requested += 1
        await self.send(ev)

    def drop_reply(self, item_id: str, forget: bool = False) -> bool:
        """The utterance was not a person: throw away the server's answer to it, whether it is still being
        generated, already complete or about to start (a cancel alone came too late: a one-word reply is
        generated before the transcript arrives). Our own requests, e.g. «Готово» after a tool, are
        kept. `forget`: also remove the utterance from the model's context. True if the answer had begun."""
        if forget and item_id:
            self._send_soon({"type": "conversation.item.delete", "item_id": item_id})
        if item_id != self._speech_item:
            return False                   # newer speech has begun: the server has interrupted that answer itself
        if self._response_after == item_id:
            if self.response_own:
                return False
            self._drop(self._response_id)
            return True
        if not self.response_active:
            self._drop_next = True
            self.speech_stopped_at = None  # nothing to wait for: the stall watchdog must not force an answer
        return False

    def _drop(self, response_id: str):
        self._dropped.add(response_id)
        if self.response_active:
            log.info("cancelling the answer to an utterance that was not speech")
            self._send_soon({"type": "response.cancel", "response_id": response_id})

    def _send_soon(self, event: dict):
        t = asyncio.get_running_loop().create_task(self.send(event))
        self._sending.add(t)
        t.add_done_callback(self._sending.discard)

    async def inject_text(self, text: str, role: str = "user", respond: bool = True):
        await self.send({"type": "conversation.item.create", "item": {
            "type": "message", "role": role, "content": [{"type": "input_text", "text": text}]}})
        if respond:
            await self.request_response()

    def turn_stuck(self, after: float) -> bool:
        """semantic_vad sometimes never ends a turn (seen: 10 s stall). True if speech stopped
        `after` seconds ago and no response has started since."""
        return (self.speech_stopped_at is not None and not self.response_active
                and time.monotonic() - self.speech_stopped_at > after)

    def turn_too_long(self, limit: float) -> bool:
        """server_vad can sit in 'speech' on steady room noise; cap a turn at `limit` seconds."""
        return (self.in_speech and self.speech_started_at is not None
                and time.monotonic() - self.speech_started_at > limit)

    async def force_turn(self):
        log.info("turn detection stalled — forcing commit + response")
        self.speech_stopped_at = None
        self.speech_started_at = None
        self.in_speech = False
        await self.send({"type": "input_audio_buffer.commit"})
        await self.send({"type": "response.create"})     # not request_response: this is the answer to the utterance
        # The forced turn is now waiting for the model: without this the idle watchdog saw
        # «nobody talking, last activity = speech start 12 s ago» and ended the session in the
        # same tick, dropping the whole long sentence.
        self.response_active = True   # until response.created/done arrives
        self.last_activity = time.monotonic()

    async def _recv(self):
        try:
            async for msg in self.ws:
                if msg.type != aiohttp.WSMsgType.TEXT:
                    if msg.type in (aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR):
                        break
                    continue
                ev = json.loads(msg.data)
                t = ev.get("type", "")
                if ev.get("response_id") in self._dropped:
                    continue
                if t == "response.output_audio.delta":
                    self.last_activity = time.monotonic()
                    self.on_audio(base64.b64decode(ev["delta"]))
                elif t == "response.created":
                    self.response_active = True
                    self.speech_stopped_at = None
                    self._response_id = ev.get("response", {}).get("id") or ""
                    self._response_after = self._speech_item
                    self.saying = ""
                    self.response_own = self._own_requested > 0
                    if self.response_own:
                        self._own_requested -= 1
                    elif self._drop_next:
                        self._drop(self._response_id)
                    self._drop_next = False
                elif t in ("response.output_audio.done", "response.done"):
                    if ev.get("response", {}).get("id") not in self._dropped:
                        self.on_audio_done()
                    if t == "response.done":
                        self.response_active = False
                        status = ev.get("response", {}).get("status")
                        if status not in ("completed", "cancelled"):
                            log.warning("response.done status=%s %s", status,
                                        json.dumps(ev.get("response", {}).get("status_details"), ensure_ascii=False))
                        else:
                            kinds = [f"{o.get('type')}:{o.get('name') or ','.join(c.get('type', '') for c in o.get('content', []))}"
                                     for o in ev.get("response", {}).get("output", [])]
                            log.info("response.done %s output=%s", status, kinds or "none (the model stayed silent)")
                elif t == "input_audio_buffer.speech_started":
                    self.last_activity = time.monotonic()
                    self.speech_stopped_at = None
                    self.speech_started_at = time.monotonic()
                    self.in_speech = True
                    self._speech_item = ev.get("item_id") or ""
                    self._drop_next = False
                    self.on_speech_started(self._speech_item)
                elif t == "input_audio_buffer.speech_stopped":
                    self.speech_stopped_at = time.monotonic()
                    self.last_activity = time.monotonic()
                    self.in_speech = False
                elif t == "response.output_audio_transcript.delta":
                    self.saying += ev.get("delta") or ""
                elif t == "response.output_audio_transcript.done":
                    if self.on_agent_transcript:
                        self.on_agent_transcript(ev.get("transcript", ""))
                elif t == "conversation.item.input_audio_transcription.completed":
                    if self.on_user_transcript:
                        self.on_user_transcript(ev.get("transcript", ""), ev.get("item_id") or "")
                elif t == "response.function_call_arguments.done":
                    name, call_id = ev.get("name"), ev.get("call_id")
                    try:
                        args = json.loads(ev.get("arguments") or "{}")
                    except json.JSONDecodeError:
                        args = {}
                    log.info("tool call %s(%s)", name, args)
                    if self.on_tool:
                        self.tool_busy = True
                        try:
                            result = await self.on_tool(name, call_id, args)
                            await self.send({"type": "conversation.item.create", "item": {
                                "type": "function_call_output", "call_id": call_id,
                                "output": result if isinstance(result, str) else json.dumps(result, ensure_ascii=False)}})
                            if not (isinstance(result, dict) and result.get("_no_response")):
                                await self.request_response()
                                self.response_active = True   # until response.created/done arrives
                        finally:
                            self.last_activity = time.monotonic()
                            self.tool_busy = False
                elif t == "session.updated":
                    self.ready.set()
                elif t == "error":
                    if (ev.get("error") or {}).get("code") == "conversation_already_has_active_response":
                        self._own_requested = max(0, self._own_requested - 1)
                    log.error("openai error: %s", json.dumps(ev.get("error"), ensure_ascii=False))
        except asyncio.CancelledError:
            pass
        except Exception as e:
            log.warning("openai ws loop ended: %s", e)
        finally:
            self.closed.set()
