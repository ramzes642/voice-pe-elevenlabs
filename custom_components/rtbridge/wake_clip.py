"""The audio that made the wake word fire, sent by the patched firmware next to the live stream.

Saved to <config>/wake_clips/ for retraining the wake word model on false wakes (see
sun-wakeword/README.md). No Home Assistant imports: unit-tested on the laptop.

Wire format (firmware: VoiceAssistant::send_wake_chunk_): VoiceAssistantAudio with
data = "WAKE" + u16 index + u16 count, data2 = 32 ms of 16 kHz s16le mono — exactly what the model
hears (channel 1, gain 4). Live chunks are 1024 bytes long, so the 8-byte header is unambiguous.
"""
from __future__ import annotations

import json
import os
import struct
import wave

RATE = 16000
MAGIC = b"WAKE"
MAX_CLIPS = 1000          # ~80 MB; the oldest go first

# What the session looked like. Only a hint for whoever listens to the clip: the wake word followed by
# silence looks exactly like a false wake.
LIKELY_TRUE, LIKELY_FALSE, UNSURE = "true", "false", "unsure"


class WakeClip:
    def __init__(self):
        self._chunks: dict[int, bytes] = {}
        self.count = 0

    def add(self, data: bytes, data2: bytes | None) -> bool:
        """True if this was a wake chunk, i.e. it must not go into the live feed."""
        if len(data) != 8 or data[:4] != MAGIC:
            return False
        index, self.count = struct.unpack("<HH", data[4:])
        if data2:
            self._chunks[index] = bytes(data2)
        return True

    @property
    def pcm(self) -> bytes | None:
        """The whole clip, or None: without its end (the last to arrive) a clip is useless."""
        if not self.count or any(i not in self._chunks for i in range(self.count)):
            return None
        return b"".join(self._chunks[i] for i in range(self.count))


def guess(did_action: bool, maybe_false: bool, reason: str) -> str:
    if did_action:
        return LIKELY_TRUE
    return LIKELY_FALSE if maybe_false or reason == "no voice" else UNSURE


def save(folder: str, name: str, pcm: bytes, meta: dict, keep: int = MAX_CLIPS) -> str:
    """Write <name>.wav + <name>.json and drop the oldest clips over `keep`."""
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, name + ".wav")
    with open(path[:-4] + ".json", "w", encoding="utf-8") as f:
        json.dump(meta, f, ensure_ascii=False)
    with wave.open(path, "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(RATE); w.writeframes(pcm)
    for old in sorted(n for n in os.listdir(folder) if n.endswith(".wav"))[:-keep]:
        for ext in (".wav", ".json"):
            try:
                os.remove(os.path.join(folder, old[:-4] + ext))
            except FileNotFoundError:
                pass
    return path
