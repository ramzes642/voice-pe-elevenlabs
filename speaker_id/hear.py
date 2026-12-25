"""What was said, by a small Russian recogniser on the Pi (GigaAM v3 CTC, int8; MIT) — POST /hear of server.py.

It gives the words with their times and, for the phrases the caller asks about, how far the audio is from each of them.
That distance is what tells a real «солнце моё» over a loud TV from a false wake: the plain text is already garbled there.
"""
import os
import threading
import time

import kaldi_native_fbank as knf
import numpy as np
import onnxruntime as ort

RATE = 16000
LETTERS = " абвгдежзийклмнопрстуфхцчшщъыьэюя"      # the model's alphabet in its order (no ё); the CTC blank comes after it
BLANK = len(LETTERS)
FRAME_S = 0.04
PAD_S = 0.3            # silence appended to the audio: without it the last word is often lost
MAX_S = 10.0


def features(x: np.ndarray) -> np.ndarray:
    """64 log-mel bands every 10 ms, as the model was trained on → [frames, 64]."""
    o = knf.FbankOptions()
    f, m = o.frame_opts, o.mel_opts
    f.dither, f.preemph_coeff, f.window_type = 0, 0, "hann"
    f.remove_dc_offset = f.round_to_power_of_two = False
    m.low_freq, m.high_freq, m.num_bins = 0, RATE // 2, 64
    fb = knf.OnlineFbank(o)
    fb.accept_waveform(RATE, x.tolist())
    fb.input_finished()
    return np.stack([fb.get_frame(i) for i in range(fb.num_frames_ready)])


def words(logp: np.ndarray) -> list[tuple[str, float, float]]:
    """The most likely reading of [frames, letters] log-probabilities → (word, start, end) in seconds."""
    out, prev = [], BLANK
    for t, i in enumerate(logp.argmax(1)):
        if i != prev and i != BLANK:
            if LETTERS[i] == " " or not out:
                out.append(["", 0.0, 0.0])
            if LETTERS[i] != " ":
                w = out[-1]
                if not w[0]:
                    w[1] = t * FRAME_S
                w[0] += LETTERS[i]
                w[2] = (t + 1) * FRAME_S
        prev = i
    return [(w, round(a, 2), round(b, 2)) for w, a, b in out if w]


def cost(logp: np.ndarray, phrase: str) -> float:
    """How much less likely (in nats) the best reading with `phrase` in it is than the best reading of all, over the same
    stretch of audio: 0 = the phrase is what is heard there, tens = nothing like it."""
    loss = logp.max(1, keepdims=True) - logp
    states = []                                        # the letters with an optional blank between them
    for ch in phrase:
        states += [BLANK, LETTERS.index(ch)]
    states = states[1:]
    best, cur = float("inf"), [float("inf")] * len(states)
    for frame in loss.tolist():
        new = []
        for j, s in enumerate(states):
            p = min(cur[j], cur[j - 1] if j else 0.0)  # stay, or come from the previous state; the phrase may start anywhere
            if j >= 2 and s != BLANK and s != states[j - 2]:
                p = min(p, cur[j - 2])                 # no blank needed between different letters
            new.append(p + frame[s])
        cur = new
        best = min(best, cur[-1])
    return best


class Hearing:
    def __init__(self, model: str, threads: int = 2):
        o = ort.SessionOptions()
        o.intra_op_num_threads, o.inter_op_num_threads = threads, 1
        o.add_session_config_entry("session.intra_op.allow_spinning", "0")     # do not burn the Pi's cores between requests
        self._net = ort.InferenceSession(model, sess_options=o, providers=["CPUExecutionProvider"])
        self._inputs = [i.name for i in self._net.get_inputs()]
        self._lock = threading.Lock()

    def log_probs(self, x: np.ndarray) -> np.ndarray:
        """`x`: 16 kHz mono, ±1 → [frames, letters]."""
        x = x * 0.5 / max(float(np.abs(x).max()), 1e-4)
        f = features(np.concatenate([x, np.zeros(int(PAD_S * RATE), np.float32)]).astype(np.float32))
        with self._lock:
            return self._net.run(None, {self._inputs[0]: f.T[None], self._inputs[1]: np.array([len(f)], np.int64)})[0][0]

    def hear(self, x: np.ndarray, phrases: list[str] = ()) -> dict:
        t = time.monotonic()
        x = x[-int(MAX_S * RATE):]
        if len(x) < 0.1 * RATE:
            return {"text": "", "words": [], "cost": {}, "dur": round(len(x) / RATE, 2), "ms": 0}
        logp = self.log_probs(x)
        w = words(logp)
        return {"text": " ".join(q[0] for q in w), "words": w,
                "cost": {p: round(cost(logp, p.lower().replace("ё", "е")), 1) for p in phrases},
                "dur": round(len(x) / RATE, 2), "ms": int(1000 * (time.monotonic() - t))}


def load(path: str) -> Hearing | None:
    """None without the model file: then the service only tells voices apart, as before."""
    return Hearing(path) if os.path.exists(path) else None
