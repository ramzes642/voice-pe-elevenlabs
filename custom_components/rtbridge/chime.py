"""Find the device's own wake chime in the mic feed so it can be muted exactly.

The chime is played by the device right after the wake word, and the voice-assistant stream opens
with a ring-buffer pre-roll of varying length (0.5-0.9 s seen), so the chime lands at a different
offset every session — a fixed mute either lets it through or eats the user's first word. The
XMOS AEC only partly cancels it (it is short and tonal). We match a log-mel-ish spectrogram of
the known chime against the first ~1.5 s of the feed (normalised 2-D correlation) and report
where it is.
"""
from __future__ import annotations

import os
import wave

import numpy as np

RATE = 16000
FRAME, HOP = 512, 160            # 32 ms window, 10 ms hop
N_BANDS = 24


def _bands() -> np.ndarray:
    """Triangular filterbank, 24 log-spaced bands 150 Hz .. 7 kHz, over the 257-bin rFFT."""
    edges = np.geomspace(150, 7000, N_BANDS + 2)
    freqs = np.fft.rfftfreq(FRAME, 1 / RATE)
    fb = np.zeros((N_BANDS, len(freqs)), dtype=np.float32)
    for i in range(N_BANDS):
        lo, mid, hi = edges[i], edges[i + 1], edges[i + 2]
        fb[i] = np.clip(np.minimum((freqs - lo) / (mid - lo), (hi - freqs) / (hi - mid)), 0, None)
    return fb


_FB = _bands()
_WIN = np.hanning(FRAME).astype(np.float32)


def features(x: np.ndarray) -> np.ndarray:
    """(frames, bands) log-energy, each frame mean-normalised across bands (spectral shape only)."""
    if len(x) < FRAME:
        return np.zeros((0, N_BANDS), dtype=np.float32)
    n = (len(x) - FRAME) // HOP + 1
    idx = np.arange(FRAME)[None, :] + HOP * np.arange(n)[:, None]
    spec = np.abs(np.fft.rfft(x[idx] * _WIN, axis=1)) ** 2
    e = np.log(spec @ _FB.T + 1e3)
    return (e - e.mean(axis=1, keepdims=True)).astype(np.float32)


class ChimeFinder:
    def __init__(self, path: str | None = None):
        path = path or os.path.join(os.path.dirname(__file__), "wake_chime.wav")
        with wave.open(path, "rb") as w:
            assert w.getframerate() == RATE and w.getnchannels() == 1
            pcm = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16).astype(np.float32)
        self.length = len(pcm) / RATE
        t = features(pcm)
        self.tmpl = (t - t.mean()) / (t.std() + 1e-6)

    def find(self, pcm: np.ndarray, min_score: float = 0.45) -> tuple[float, float] | None:
        """Best (start_s, score) of the chime in `pcm` (float32 or int16 samples at 16 kHz), or None.
        The chime may be partly cut at the start of the feed: offsets down to -60 % of its length
        are tried (only the overlapping part is compared)."""
        f = features(np.asarray(pcm, dtype=np.float32))
        T = len(self.tmpl)
        if len(f) < T // 3:
            return None
        best, best_i = 0.0, None
        for i in range(-int(T * 0.6), len(f) - T // 3):
            a, b = max(0, i), min(len(f), i + T)
            seg = f[a:b]
            tm = self.tmpl[a - i:b - i]
            seg = (seg - seg.mean()) / (seg.std() + 1e-6)
            score = float((seg * tm).mean())
            if score > best:
                best, best_i = score, i
        if best_i is None or best < min_score:
            return None
        return best_i * HOP / RATE, best


TAIL_S = 0.10            # the chime's ringing after the matched part, about -25 dBFS
SPEECH_DBFS = -18.0      # louder than any ringing seen (-21): the user is already talking


def cut_end(pcm: np.ndarray, end: int) -> int:
    """Where to stop muting: `end`, plus the ringing — unless the user starts talking right after the
    chime. Then nothing extra is cut, or a quick «Включи…» loses its first sound (→ «Ключи»)."""
    after = pcm[end:end + int((TAIL_S + 0.06) * RATE)].astype(np.float32)
    n = RATE // 50
    limit = 32768 * 10 ** (SPEECH_DBFS / 20)
    if any(np.sqrt((after[i:i + n] ** 2).mean()) > limit for i in range(0, len(after) - n + 1, n)):
        return end
    return end + int(TAIL_S * RATE)
