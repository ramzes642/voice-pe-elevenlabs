"""What the microphone heard, read by the Russian recogniser on the Pi (speaker_id/hear.py).

Two questions nobody else answers while a TV is on or people talk to each other:
  * was it really «солнце моё»? The wake word model also fires on ordinary Russian speech, about three times per hour of it;
  * did somebody say «стоп»? The device listens for it only while it speaks itself, and OpenAI's transcript of a turn with
    several voices in it is garbage (a «стоп» came back as «Сидел с глиной за стол», 2026-12-25).
No Home Assistant imports: unit-tested on the laptop.
"""
from __future__ import annotations

import asyncio
import logging
from typing import Awaitable, Callable, Sequence

import aiohttp
import numpy as np

log = logging.getLogger(__name__)
RATE = 16000
HEAR_TIMEOUT_S = 2.0       # a two-second window takes the Pi 0.17 s

WAKE_PHRASES = ("солнце мое", "солнце моя", "сонце мое", "сонце моя", "солнцемое", "солнцемоя")   # the ways people slur it
# How far from «солнце моё» the audio may be (nats, see cost() in hear.py). Measured on the clips saved by 2026-12-25: all 17 real
# ones 0; with a TV mixed in 15 / 10 / 5 / 0 dB below the voice 100 / 100 / 91 / 63 % stay under the limit. False wakes: 10.7-45 in
# this house (one of five passes), 34 and more for 38 provoked with recorded speech.
WAKE_COST = 15.0
WAKE_WINDOWS = (1.5, 2.0)  # s before the detection, whichever fits better
WAKE_CLIP_S = 1.0          # no clip by then: it will not come (a button, or two wakes within seconds)

Hear = Callable[[bytes, Sequence[str]], Awaitable[dict]]


async def hear(http: aiohttp.ClientSession, url: str, pcm: bytes, phrases: Sequence[str] = ()) -> dict:
    """`pcm`: s16le 16 kHz mono → {"text", "words": [[word, start, end]…], "cost": {phrase: nats}, "dur"}."""
    async with http.post(url + "/hear", params=[("phrase", p) for p in phrases], data=pcm,
                         timeout=aiohttp.ClientTimeout(total=HEAR_TIMEOUT_S)) as r:
        res = await r.json()
        if r.status != 200:
            raise RuntimeError(res.get("error") or f"HTTP {r.status}")
        return res


async def wake_cost(ask: Hear, clip) -> tuple[float, str]:
    """How far the audio that fired the wake word model (a WakeClip, still arriving) is from «солнце моё», and what was said."""
    best, text = float("inf"), ""
    since = asyncio.get_running_loop().time()
    for sec in WAKE_WINDOWS:
        while (pcm := clip.tail(sec)) is None:
            if not clip.count and asyncio.get_running_loop().time() - since > WAKE_CLIP_S:
                raise TimeoutError("the device sent no clip")
            await asyncio.sleep(0.02)
        res = await ask(pcm, WAKE_PHRASES)
        best, text = min(best, *res["cost"].values()), res["text"]
        if best <= WAKE_COST:
            break
    return best, text


class StopEar:
    """Reads the microphone feed two seconds at a time and passes the words on. One request at a time: a busy Pi listens
    less often instead of falling behind."""
    WINDOW_S, STEP_S = 2.0, 0.4
    QUIET_S, QUIET_RMS = 0.8, 60      # nothing louder than this lately: nobody has spoken
    MAX_FAILURES = 3                  # in a row: no such service, leave it for this session

    def __init__(self, ask: Hear, on_words: Callable[[list, float], None]):
        self._ask, self._on_words = ask, on_words
        self._buf = bytearray()
        self._fresh = 0
        self._failures = 0
        self._task: asyncio.Task | None = None

    def feed(self, pcm: bytes):
        self._buf += pcm
        del self._buf[:-int(self.WINDOW_S * RATE) * 2]
        self._fresh += len(pcm)
        if (self._fresh < self.STEP_S * RATE * 2 or self._failures >= self.MAX_FAILURES
                or (self._task and not self._task.done())):
            return
        self._fresh = 0
        if not self._quiet():
            self._task = asyncio.get_running_loop().create_task(self._listen(bytes(self._buf)))

    def _quiet(self) -> bool:
        x = np.frombuffer(bytes(self._buf[-int(self.QUIET_S * RATE) * 2:]), np.int16).astype(np.float32)
        x = x[:len(x) // 1600 * 1600].reshape(-1, 1600)
        return len(x) == 0 or float(np.sqrt((x ** 2).mean(1)).max()) < self.QUIET_RMS

    async def _listen(self, pcm: bytes):
        try:
            res = await self._ask(pcm, ())
        except Exception as e:  # noqa: BLE001 - without it «стоп» still works the other ways
            self._failures += 1
            log.warning("the recogniser on the Pi does not answer: %s", str(e) or type(e).__name__)
            return
        self._failures = 0
        self._on_words(res["words"], res["dur"])

    def close(self):
        self._failures = self.MAX_FAILURES
        if self._task:
            self._task.cancel()
