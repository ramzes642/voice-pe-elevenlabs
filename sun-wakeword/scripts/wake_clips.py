"""Clips of the wake word firing on the speaker: fetch, label by ear, compare models.

    python scripts/wake_clips.py pull                 # Pi → data/wake_clips/raw/
    python scripts/wake_clips.py review               # http://127.0.0.1:8377, answers → labels.json
    python scripts/wake_clips.py score [a.tflite ...]  # in .venv: how old / new models behave

pull and review need only the standard library. The bridge guesses a label from how the session went
(meta "guess"); it is a hint, nothing is used for training until a human has listened to the clip.
These are recordings of the household: data/ is gitignored, keep it that way (the repo is public).
"""
import argparse
import array
import http.server
import io
import json
import subprocess
import sys
import wave
import zlib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CLIPS = ROOT / "data" / "wake_clips"
RAW, LABELS = CLIPS / "raw", CLIPS / "labels.json"
REMOTE = "rpi:/root/ha-config/wake_clips/"
ANSWERS = ("true", "false", "skip")
CUTOFFS = (0.85, 0.93, 0.97)     # wake_word_sensitivity presets in the firmware YAML
WINDOW = 10                      # sliding_window_size in sun.json


def load_labels() -> dict:
    return json.loads(LABELS.read_text()) if LABELS.exists() else {}


def held_out(name: str) -> bool:
    """A fixed fifth of the clips is never trained on, so that models can be compared honestly."""
    return zlib.crc32(name.encode()) % 5 == 0


def labelled(answer: str, held: bool | None = None) -> list[Path]:
    """Clips with this answer; held: None = all, True = the held-out ones, False = for training."""
    return [RAW / f"{n}.wav" for n, a in sorted(load_labels().items())
            if a == answer and (RAW / f"{n}.wav").exists() and (held is None or held_out(n) == held)]


def pull(args):
    RAW.mkdir(parents=True, exist_ok=True)
    # no --delete: the Pi keeps only the newest clips, the laptop keeps them all
    subprocess.run(["rsync", "-a", "--no-owner", "--no-group", "--rsync-path=sudo rsync", args.remote, f"{RAW}/"], check=True)
    todo = {p.stem for p in RAW.glob("*.wav")} - load_labels().keys()
    print(f"{len(list(RAW.glob('*.wav')))} clips, {len(todo)} to review")


PAGE = """<!doctype html><html lang="ru"><meta charset="utf-8"><title>Срабатывания «солнце моё»</title>
<style>body{font:18px system-ui;max-width:640px;margin:40px auto;padding:0 16px;color-scheme:light dark}
button{font:inherit;padding:12px 18px;margin:4px 8px 4px 0;cursor:pointer}audio{width:100%;margin:16px 0}
#meta{opacity:.75;white-space:pre-line}</style>
<h1>Это «солнце моё»?</h1><p id="left"></p><audio id="a" controls></audio><p id="meta"></p>
<div id="b"><button data-a="true">1 · Да</button><button data-a="false">2 · Нет, ложное</button>
<button data-a="skip">3 · Непонятно</button><button id="back">← Назад</button></div>
<p>Пробел — послушать ещё раз.</p>
<script>
const $=id=>document.getElementById(id),GUESS={true:"похоже на настоящее",false:"похоже на ложное",unsure:"неясно"};
let clips=[],i=0;
function show(){
  const c=clips[i],left=clips.filter(x=>!x.answer).length;
  $("left").textContent="Осталось: "+left;
  $("b").hidden=$("a").hidden=!c;
  if(!c){$("meta").textContent="Всё размечено.";return}
  $("meta").textContent=c.name+"\\nДогадка моста: "+(GUESS[c.guess]||"—")+(c.heard?"\\nРаспознаватель услышал: "+c.heard:"")+
    (c.user.length?"\\nПотом сказали: "+c.user.join(" / "):"")+(c.answer?"\\nВаш ответ: "+c.answer:"");
  $("a").src="/clip/"+c.name+".wav";$("a").play().catch(()=>{});
}
async function answer(a){
  const c=clips[i];if(!c)return;
  const r=await fetch("/label",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({name:c.name,answer:a})});
  if(!r.ok){alert("Не сохранилось");return}
  c.answer=a;i++;show();
}
document.querySelectorAll("[data-a]").forEach(b=>b.onclick=()=>answer(b.dataset.a));
$("back").onclick=()=>{if(i>0){i--;show()}};
onkeydown=e=>{const k={1:"true",2:"false",3:"skip"}[e.key];if(k)answer(k);
  if(e.key===" "){e.preventDefault();$("a").currentTime=0;$("a").play()}};
fetch("/clips").then(r=>r.json()).then(c=>{clips=c;show()});
</script></html>"""


def clip_info(path: Path) -> dict:
    try:
        meta = json.loads(path.with_suffix(".json").read_text())
    except (OSError, ValueError):
        meta = {}
    return {"name": path.stem, "guess": meta.get("guess"), "heard": meta.get("heard"), "user": meta.get("user") or [], "answer": None}


def audible(path: Path) -> bytes:
    """The clip made loud enough to listen to: the model's channel is quiet, speech peaks near 1 % of full
    scale. Only for the ears, the file (and so the training data) keeps the level the model heard."""
    with wave.open(str(path)) as w:
        params, pcm = w.getparams(), array.array("h", w.readframes(w.getnframes()))
    gain = min(100.0, 20000 / max(1, max(map(abs, pcm), default=1)))
    out = io.BytesIO()
    with wave.open(out, "wb") as w:
        w.setparams(params)
        w.writeframes(array.array("h", (int(x * gain) for x in pcm)).tobytes())
    return out.getvalue()


class Review(http.server.BaseHTTPRequestHandler):
    def _send(self, body: bytes, ctype: str, code: int = 200):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _names(self) -> dict[str, Path]:
        return {p.stem: p for p in sorted(RAW.glob("*.wav"))}

    def do_GET(self):
        if self.path == "/":
            return self._send(PAGE.encode(), "text/html; charset=utf-8")
        if self.path == "/clips":
            done = load_labels()
            return self._send(json.dumps([clip_info(p) for n, p in self._names().items() if n not in done]).encode(),
                              "application/json")
        clip = self._names().get(self.path.removeprefix("/clip/").removesuffix(".wav"))
        if clip:
            return self._send(audible(clip), "audio/wav")
        self._send(b"not found", "text/plain", 404)

    def do_POST(self):
        # the JSON content type is what keeps other web pages from posting here (CORS preflight)
        if self.path != "/label" or self.headers.get("Content-Type") != "application/json":
            return self._send(b"no", "text/plain", 400)
        try:
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
            name, answer = body["name"], body["answer"]
        except (ValueError, KeyError, TypeError):
            return self._send(b"no", "text/plain", 400)
        if name not in self._names() or answer not in ANSWERS:
            return self._send(b"no", "text/plain", 400)
        labels = load_labels()
        labels[name] = answer
        tmp = LABELS.with_suffix(".tmp")
        tmp.write_text(json.dumps(labels, indent=1, sort_keys=True))
        tmp.replace(LABELS)
        self._send(b"{}", "application/json")

    def log_message(self, *a):
        pass


def review(args):
    RAW.mkdir(parents=True, exist_ok=True)
    print(f"http://127.0.0.1:{args.port} (Ctrl+C to stop)")
    try:
        http.server.HTTPServer(("127.0.0.1", args.port), Review).serve_forever()   # one request at a time: no races on the file
    except KeyboardInterrupt:
        pass


def peak(model_path: Path, wav: Path) -> float:
    """What the firmware compares with the cutoff: the highest mean of WINDOW consecutive probabilities.
    Close to the device, not equal: there the audio front end has been running long before the clip."""
    import numpy as np
    import scipy.io.wavfile
    from microwakeword.audio.audio_utils import generate_features_for_clip
    from microwakeword.inference import Model
    rate, pcm = scipy.io.wavfile.read(wav)
    assert rate == 16000 and pcm.ndim == 1, wav
    pcm = np.concatenate([pcm, np.zeros(rate // 2, pcm.dtype)])   # the window fills after the phrase has ended
    # the same features as in training; Model.predict_clip does not match the patched audio_utils
    p = np.asarray(Model(str(model_path)).predict_spectrogram(generate_features_for_clip(pcm, 10, use_c=False)), dtype=float)
    return float(np.convolve(p, np.ones(WINDOW) / WINDOW, "valid").max()) if len(p) >= WINDOW else 0.0


def score(args):
    sys.path.insert(0, str(ROOT / "micro-wake-word"))
    sets = [("ложные, отложенные", labelled("false", held=True), "меньше — лучше"),
            ("ложные, в обучении", labelled("false", held=False), "меньше — лучше"),
            ("настоящие, отложенные", labelled("true", held=True), "больше — лучше"),
            ("настоящие, в обучении", labelled("true", held=False), "больше — лучше"),
            ("диктофон, «солнце моё»", sorted((ROOT / "data/positive_samples/my_v1").glob("*.wav")), "больше — лучше"),
            ("моя обычная речь", sorted((ROOT / "data/negative_audio_my").glob("*.wav")), "меньше — лучше")]
    for model in args.models or [ROOT / "firmware" / "sun.tflite"]:
        print(f"\n{model}\n{'сработало при пороге':<24}{'клипов':>7}" + "".join(f"{c:>7}" for c in CUTOFFS))
        for title, wavs, want in sets:
            if wavs:
                peaks = [peak(model, w) for w in wavs]
                print(f"{title:<24}{len(wavs):>7}" + "".join(f"{sum(p > c for p in peaks):>7}" for c in CUTOFFS) + f"   {want}")
                if args.verbose:
                    for w, p in zip(wavs, peaks):
                        print(f"    {p:.3f}  {w.name}")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(required=True)
    p = sub.add_parser("pull"); p.set_defaults(run=pull); p.add_argument("--remote", default=REMOTE)
    p = sub.add_parser("review"); p.set_defaults(run=review); p.add_argument("--port", type=int, default=8377)
    p = sub.add_parser("score"); p.set_defaults(run=score)
    p.add_argument("models", nargs="*", type=Path); p.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args()
    args.run(args)


if __name__ == "__main__":
    main()
