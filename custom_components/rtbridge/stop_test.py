"""A test: can the speaker hear «стоп» over its own voice?

The speaker reads TEXT aloud for a minute and the user says «стоп» after every number in it. Both microphone
channels are recorded raw, each with its own stage of the XMOS processing (VoicePE.set_mic_stages), so every
«стоп» is captured in two variants at once. Nothing reacts to it meanwhile: the stop word is not armed and
OpenAI gets no audio.

Armed by <config>/rtbridge.stoptest, one «channel 0/channel 1» pair per run: "AEC/NS NONE/IC" (make stop-test).
Then «солнце моё» + «проверка» does one run; «солнце моё» in the middle of it aborts. Without that file
nothing here is reachable. Results in <config>/stop_test/: <UTC>.wav (left = channel 0, right = channel 1),
<UTC>.json and reference.wav, the audio that was played.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
import wave

import numpy as np
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .const import STREAM_PATH
from .http import Stream, new_stream
from .openai_rt import RATE as REF_RATE, RealtimeSession
from .wake_clip import MAGIC as WAKE_MAGIC, RATE as MIC_RATE

log = logging.getLogger(__name__)
PLAN_FILE, FOLDER = "rtbridge.stoptest", "stop_test"
STAGES = {"NONE", "AEC", "IC", "NS", "AGC"}
MAX_RUN_S = 150.0
MIN_REFERENCE_S = 30.0

READER = ("Ты диктор. Прочитай вслух следующий текст дословно: ничего не добавляй, не пропускай и не комментируй. "
          "Говори обычным разговорным тоном и темпом, без длинных пауз, после чисел паузу не делай. Текст: ")
# The part before the first number is the control: the speaker alone, nobody answers.
TEXT = (
    "Начинаем проверку. Сначала просто послушайте меня и ничего не говорите. За окном сейчас темно и тихо, в доме "
    "тепло, чайник уже закипел, и можно спокойно посидеть и поговорить. А вот теперь перебивайте меня после каждого "
    "числа. "
    "Один, и на кухне пахнет свежим кофе, а за стеной негромко играет знакомая музыка. "
    "Два, и соседи выгуливают большую рыжую собаку, которая очень любит снег и громко лает. "
    "Три, и по радио обещают прохладный день, небольшой дождь и сильный ветер ближе к вечеру. "
    "Четыре, и нужно не забыть купить молоко, хлеб, немного сыра и зелёные яблоки. "
    "Пять, и дети собирают на ковре длинную железную дорогу с мостами и тоннелями. "
    "Шесть, и в гостиной горит тёплый свет, а на диване спит толстый ленивый кот. "
    "Семь, и телевизор показывает старый фильм про путешествие вокруг света на воздушном шаре. "
    "Восемь, и бабушка печёт пирог с капустой, поэтому вся семья собирается за столом. "
    "Девять, и пора поливать цветы, открывать окна и понемногу собираться на работу. "
    "Десять, и на этом проверка закончена, большое спасибо за помощь, можно отдыхать.")


def wants_test(text: str) -> bool:
    return bool(re.search(r"\bпроверк", text.lower()))


def load_plan(path: str) -> list[tuple[str, str]]:
    try:
        with open(path) as f:
            pairs = [w.upper().split("/") for w in f.read().split()]
    except OSError:
        return []
    return [(p[0], p[1]) for p in pairs if len(p) == 2 and set(p) <= STAGES]


def save_plan(path: str, runs: list[tuple[str, str]]) -> None:
    if runs:
        with open(path, "w") as f:
            f.write(" ".join("/".join(r) for r in runs) + "\n")
    elif os.path.exists(path):
        os.remove(path)


def read_wav(path: str) -> bytes | None:
    try:
        with wave.open(path) as w:
            return w.readframes(w.getnframes())
    except OSError:
        return None


def write_wav(path: str, pcm: bytes, channels: int, rate: int) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with wave.open(path, "wb") as w:
        w.setnchannels(channels); w.setsampwidth(2); w.setframerate(rate); w.writeframes(pcm)


async def arm(bridge) -> None:
    """Called when the bridge starts. The text is read once, beforehand and in the speaker's usual voice, so
    that every run plays exactly the same audio."""
    hass = bridge.hass
    plan = await hass.async_add_executor_job(load_plan, hass.config.path(PLAN_FILE))
    if not plan:
        return
    try:
        path = hass.config.path(FOLDER, "reference.wav")
        if await hass.async_add_executor_job(read_wav, path) is None:
            pcm = await _read_aloud(bridge)
            if len(pcm) < MIN_REFERENCE_S * REF_RATE * 2:
                log.warning("stop test: the model read only %.0f s of the text, not armed", len(pcm) / REF_RATE / 2)
                return
            await hass.async_add_executor_job(write_wav, path, pcm, 1, REF_RATE)
    except Exception:  # noqa: BLE001 - a test must never break the bridge
        log.exception("stop test: could not prepare the audio")
        return
    bridge.stop_test = plan
    log.info("stop test armed (%s): «солнце моё», then «проверка»", plan)


async def _read_aloud(bridge) -> bytes:
    pcm, done = bytearray(), asyncio.Event()
    oai = RealtimeSession(async_get_clientsession(bridge.hass), bridge.api_key, model=bridge.model, voice=bridge.voice,
                          instructions=READER, tools=[], language=bridge.language, eagerness=bridge.eagerness,
                          on_audio=pcm.extend, on_audio_done=done.set, on_speech_started=lambda item_id: None)
    try:
        await oai.connect()
        await asyncio.wait_for(oai.ready.wait(), 15)
        await oai.request_response(READER + TEXT)
        await asyncio.wait_for(done.wait(), 120)
    finally:
        await oai.close()
    return bytes(pcm)


class StopTest:
    """One run. Takes the place of the Session: the device goes on streaming the microphones."""

    def __init__(self, bridge, stages: tuple[str, str]):
        self.b, self.stages = bridge, stages
        self.id = f"stoptest{int(time.time())}"
        self.ending = False
        self.mic = (bytearray(), bytearray())
        self.marks: dict[str, float] = {}      # event → seconds from the start of the recording
        self.stream: Stream | None = None
        self._task: asyncio.Task | None = None

    async def start(self):
        self._task = asyncio.create_task(self._run())

    async def on_audio(self, data: bytes, data2: bytes | None):
        if data[:4] == WAKE_MAGIC and len(data) == 8:
            return
        self.mic[0].extend(data)
        self.mic[1].extend(data2 or b"")

    def _mark(self, name: str):
        self.marks[name] = round(len(self.mic[1]) / 2 / MIC_RATE, 3)

    async def _run(self):
        dev, hass = self.b.dev, self.b.hass
        try:
            reference = await hass.async_add_executor_job(read_wav, hass.config.path(FOLDER, "reference.wav"))
            if not reference or not dev.set_mic_stages(*self.stages):
                await self.end("no reference audio, or a firmware that cannot switch the stages")
                return
            await asyncio.sleep(0.6)            # what the device had buffered was made with the old stages
            if not self.mic[1]:                 # it was stopped while the Session was handing over
                await self.end("the device is not listening")
                return
            self.stream = new_stream(hass, REF_RATE)
            for i in range(0, len(reference), 4800):
                self.stream.push(reference[i:i + 4800])
            self.stream.close()
            self._mark("play")
            t0 = time.monotonic()
            dev.play_url(self.b.base_url + STREAM_PATH.format(sid=self.stream.id))
            await dev.wait_playback_done(MAX_RUN_S)
            self._mark("idle")
            played = time.monotonic() - t0
            await asyncio.sleep(0.5)
            if played < 0.9 * len(reference) / 2 / REF_RATE:
                await self.end(f"playback stopped after {played:.0f} s")
            elif len(self.mic[1]) < played * MIC_RATE:      # less than half of what should have come
                await self.end("no microphone audio")
            else:
                await self.end("done", completed=True)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            log.exception("stop test failed")
            await self.end("error")

    async def end(self, reason: str, completed: bool = False):
        if self.ending:
            return
        self.ending = True
        b, hass = self.b, self.b.hass
        b.dev.set_mic_stages()                  # back to normal before anything that takes time
        if self.stream:
            self.stream.close(discard=True)
            self.stream.discard = True          # closed already, but still being paced out
        b.dev.session_end()
        hass.bus.async_fire("rtbridge_session", {"state": "idle", "session": self.id, "reason": reason,
                                                 "heard_voice": False, "speaker": "", "speaker_status": ""})
        try:
            await hass.async_add_executor_job(self._save, hass.config.path(FOLDER, time.strftime("%Y%m%d_%H%M%S")), reason)
            if completed:
                b.stop_test = b.stop_test[1:]
                await hass.async_add_executor_job(save_plan, hass.config.path(PLAN_FILE), b.stop_test)
        except OSError as e:
            log.warning("stop test not saved: %s", e)
        log.info("stop test %s: %s, %d run(s) left", "/".join(self.stages), reason, len(b.stop_test))
        if self._task and self._task is not asyncio.current_task():
            self._task.cancel()

    def _save(self, path: str, reason: str):
        ch = [np.frombuffer(bytes(c[:len(c) // 2 * 2]), dtype=np.int16) for c in self.mic]
        n = min(map(len, ch))
        write_wav(path + ".wav", np.stack([c[:n] for c in ch], axis=1).tobytes(), 2, MIC_RATE)
        with open(path + ".json", "w") as f:
            json.dump({"stages": self.stages, "reason": reason, "marks": self.marks, "volume": self.b.dev.volume,
                       "samples": [len(c) for c in ch]}, f)
