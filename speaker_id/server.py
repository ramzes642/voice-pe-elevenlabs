"""speaker-id: who is talking to «Солнце моё», and what was said. Runs on the Pi next to Home Assistant (127.0.0.1:10410).

POST /hear[?phrase=…&phrase=…]   body = PCM16LE 16 kHz mono  → {"text", "words": [[word, start, end]…], "cost": {phrase: nats}, …}
                          see hear.py; the bridge asks here whether it was really «солнце моё» and whether somebody said «стоп»
POST /identify            body = PCM16LE 16 kHz mono  → {"speaker", "name", "score", "status", "scores", "dur"}
POST /enroll?name=tanya[&display=Таня][&role=trusted]  body = PCM16LE  → adds a voice sample
POST /role?name=petya&role=guest   roles: admin (Roman) / trusted (Tanya) / guest (household, friends) / pending (unconfirmed)
POST /enroll_rec?name=roman&file=<rec.wav>&start=s&end=s  (sample cut from /recs, the rtbridge recordings)
GET  /voices              → samples per person;  DELETE /voices?name=x[&last=1]
GET  /health

status: "known" (score ≥ KNOWN), "unsure" (UNSURE ≤ score < KNOWN, best guess in speaker), "stranger".
Score = cosine of the utterance embedding to the person's centroid (CAM++ VoxCeleb, sherpa-onnx).
"""
import io, json, os, threading, time, wave
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import numpy as np
import sherpa_onnx

import hear

MODEL = os.environ.get("SPK_MODEL", "/models/3dspeaker_speech_campplus_sv_en_voxceleb_16k.onnx")
HEAR_MODEL = os.environ.get("SPK_HEAR_MODEL", "/models/gigaam-v3-ctc/model.int8.onnx")
DATA = os.environ.get("SPK_DATA", "/data/voices.json")
RECS = os.environ.get("SPK_RECS", "/recs")
KNOWN = float(os.environ.get("SPK_KNOWN", "0.45"))
UNSURE = float(os.environ.get("SPK_UNSURE", "0.30"))
MIN_S, MAX_S = 0.6, 8.0
AUTO_MAX = int(os.environ.get("SPK_AUTO_MAX", "40"))

ex = sherpa_onnx.SpeakerEmbeddingExtractor(sherpa_onnx.SpeakerEmbeddingExtractorConfig(model=MODEL, num_threads=2))
lock = threading.Lock()
hearing = hear.load(HEAR_MODEL)
voices: dict = json.load(open(DATA)) if os.path.exists(DATA) else {}


def save():
    tmp = DATA + ".tmp"
    json.dump(voices, open(tmp, "w"), ensure_ascii=False)
    os.replace(tmp, DATA)


def embed(x: np.ndarray) -> np.ndarray:
    x = x[: int(MAX_S * 16000)]
    with lock:
        s = ex.create_stream(); s.accept_waveform(16000, x); s.input_finished()
        v = np.array(ex.compute(s), dtype=np.float32)
    return v / (np.linalg.norm(v) + 1e-9)


def pcm(b: bytes) -> np.ndarray:
    return np.frombuffer(b[: len(b) // 2 * 2], dtype=np.int16).astype(np.float32) / 32768.0


def identify(x: np.ndarray) -> dict:
    dur = len(x) / 16000
    if dur < MIN_S:
        return {"status": "too_short", "speaker": None, "name": None, "score": 0.0, "scores": {}, "dur": round(dur, 2)}
    t = time.monotonic()
    v = embed(x)
    scores = {}
    for k, p in voices.items():
        E = np.array(p["embs"], dtype=np.float32)
        c = E.mean(0); c /= np.linalg.norm(c) + 1e-9
        scores[k] = round(float(v @ c), 3)
    best = max(scores, key=scores.get) if scores else None
    sc = scores.get(best, 0.0)
    status = "known" if sc >= KNOWN else "unsure" if sc >= UNSURE else "stranger"
    return {"status": status, "speaker": best if status != "stranger" else None,
            "name": voices[best]["display"] if best and status != "stranger" else None,
            "role": voices[best].get("role", "guest") if best and status != "stranger" else None,
            "score": sc, "scores": scores, "dur": round(dur, 2), "ms": int(1000 * (time.monotonic() - t))}


def read_rec(name: str, start: float, end: float) -> np.ndarray:
    with wave.open(os.path.join(RECS, os.path.basename(name))) as w:
        assert w.getframerate() == 16000 and w.getnchannels() == 1
        w.setpos(int(start * 16000))
        return pcm(w.readframes(int((end - start) * 16000)))


ROLES = ("admin", "trusted", "guest", "pending")   # pending = introduced themselves, Roman has not confirmed


def enroll(name: str, display: str | None, x: np.ndarray, src: str, role: str | None = None) -> dict:
    if len(x) / 16000 < 1.0:
        return {"error": "sample shorter than 1 s"}
    v = embed(x)
    p = voices.setdefault(name, {"display": display or name.capitalize(), "role": "guest", "embs": [], "src": []})
    if display:
        p["display"] = display
    if role in ROLES:
        p["role"] = role
    p["embs"].append([round(float(a), 5) for a in v]); p["src"].append(src)
    # auto-learned samples (rtbridge, low-confidence but confirmed sessions) are a rolling window: the oldest
    # auto sample goes once there are more than AUTO_MAX; hand-picked samples are never dropped
    auto = [i for i, s_ in enumerate(p["src"]) if s_.startswith("auto")]
    while len(auto) > AUTO_MAX:
        i = auto.pop(0); del p["embs"][i]; del p["src"][i]
        auto = [j - 1 if j > i else j for j in auto]
    save()
    return {"ok": True, "name": name, "samples": len(p["embs"])}


class H(BaseHTTPRequestHandler):
    def _out(self, code: int, obj: dict):
        b = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code); self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)

    def log_message(self, fmt, *a):
        pass

    def do_GET(self):
        u = urlparse(self.path)
        if u.path == "/health":
            return self._out(200, {"ok": True, "voices": list(voices), "hears": hearing is not None})
        if u.path == "/voices":
            return self._out(200, {k: {"display": p["display"], "role": p.get("role", "guest"),
                                       "samples": len(p["embs"]), "src": p["src"][-5:]}
                                   for k, p in voices.items()})
        self._out(404, {"error": "not found"})

    def do_DELETE(self):
        q = parse_qs(urlparse(self.path).query)
        name = q.get("name", [""])[0]
        if name not in voices:
            return self._out(404, {"error": "no such voice"})
        if q.get("last"):
            voices[name]["embs"].pop(); voices[name]["src"].pop()
            if not voices[name]["embs"]:
                del voices[name]
        else:
            del voices[name]
        save(); self._out(200, {"ok": True})

    def do_POST(self):
        u = urlparse(self.path); q = parse_qs(u.query)
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        try:
            if u.path == "/hear":
                if hearing is None:
                    return self._out(503, {"error": f"no speech model at {HEAR_MODEL}"})
                return self._out(200, hearing.hear(pcm(body), q.get("phrase", [])))
            if u.path == "/identify":
                return self._out(200, identify(pcm(body)))
            if u.path == "/enroll":
                return self._out(200, enroll(q["name"][0], q.get("display", [None])[0], pcm(body),
                                             q.get("src", ["upload"])[0] + " " + time.strftime("%F %T"), q.get("role", [None])[0]))
            if u.path == "/role":
                n, r = q["name"][0], q["role"][0]
                if n not in voices or r not in ROLES:
                    return self._out(400, {"error": "unknown name or role"})
                voices[n]["role"] = r; save()
                return self._out(200, {"ok": True, "name": n, "role": r})
            if u.path == "/enroll_rec":
                f, s, e = q["file"][0], float(q["start"][0]), float(q["end"][0])
                return self._out(200, enroll(q["name"][0], q.get("display", [None])[0], read_rec(f, s, e), f"{f}@{s}-{e}",
                                             q.get("role", [None])[0]))
            if u.path == "/identify_rec":
                f, s, e = q["file"][0], float(q["start"][0]), float(q["end"][0])
                return self._out(200, identify(read_rec(f, s, e)))
        except Exception as ex_:  # noqa: BLE001
            return self._out(400, {"error": f"{type(ex_).__name__}: {ex_}"})
        self._out(404, {"error": "not found"})


if __name__ == "__main__":
    port = int(os.environ.get("SPK_PORT", "10410"))
    print(f"speaker-id on 127.0.0.1:{port}, voices: {list(voices)}, hears words: {hearing is not None}", flush=True)
    ThreadingHTTPServer(("127.0.0.1", port), H).serve_forever()
