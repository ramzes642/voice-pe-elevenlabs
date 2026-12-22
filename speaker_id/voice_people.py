#!/usr/bin/env python3
"""Voices the speaker «Солнце моё» recognizes (speaker-id on the Pi, 127.0.0.1:10410 via ssh ramzes@rpi).

  voice_people.py list                                   people, roles, sample counts
  voice_people.py recent [-n 15]                         last speaker sessions: time, who it thought, what was said
  voice_people.py add <id> --name Петя [--role guest] --rec 20261218_101500 [--rec …]
                                                         enroll from speaker sessions (uses <ts>_spk.wav = the exact
                                                         voiced audio the speaker identified)
  voice_people.py add <id> --name Петя [--role guest] --file note.mp4 [--file …]
                                                         enroll from a Telegram voice/video note (single speaker!)
  voice_people.py add <id> --name Петя --role pending --session s1797565000
                                                         enroll from a speaker session id (from the ГОЛОС hand-off);
                                                         waits up to 60 s for the session to end and be written
  voice_people.py role <id> admin|trusted|guest|pending
  voice_people.py remove <id> [--last]                   forget a person (or only the last sample)
  voice_people.py check --rec <ts> | --file f            who would it be, without enrolling

Roles: admin = Roman, trusted = Tanya (everything), guest = home control + tricks + messages to Roman/Tanya, no
personal data, cannot teach tricks; pending = a stranger who introduced themselves, waiting for Roman's OK (the
speaker does nothing for them, forwards requests to Roman). Only Roman or Tanya may add people or change roles.
"""
import argparse, json, os, shlex, subprocess, sys, tempfile

PI = "ramzes@rpi"
SVC = "http://127.0.0.1:10410"
RECS = "/root/ha-config/rtbridge_rec"


def ssh(cmd: str, data: bytes | None = None) -> str:
    r = subprocess.run(["ssh", "-o", "BatchMode=yes", PI, cmd], input=data, capture_output=True, timeout=90)
    if r.returncode:
        sys.exit(f"ssh failed: {r.stderr.decode()[-300:]}")
    return r.stdout.decode()


def api(method: str, path: str, data: bytes | None = None) -> dict:
    out = ssh(f"curl -s -X {method} {'--data-binary @-' if data is not None else ''} '{SVC}{path}'", data)
    return json.loads(out or "{}")


def q(s: str) -> str:
    from urllib.parse import quote
    return quote(s)


def rec_pcm(ts: str) -> bytes:
    """Voiced audio of a session: <ts>_spk.wav if present, else 0.85-6 s of the full recording."""
    out = ssh(f"sudo sh -c '[ -f {RECS}/{ts}_spk.wav ] && echo YES || echo NONE'")
    if out.startswith("YES"):
        return subprocess.run(["ssh", "-o", "BatchMode=yes", PI, f"sudo cat {RECS}/{ts}_spk.wav"],
                              capture_output=True).stdout[44:]
    raw = subprocess.run(["ssh", "-o", "BatchMode=yes", PI, f"sudo cat {RECS}/{ts}.wav"], capture_output=True).stdout
    return raw[44 + int(0.85 * 32000): 44 + 6 * 32000]


def session_ts(sid: str, wait: float = 60.0) -> str:
    """Recording timestamp of a speaker session id (its <ts>.json is written when the session ends)."""
    import time
    t0 = time.time()
    while True:
        inner = f"cd {RECS} && grep -l -F '\"session\": \"{sid}\"' *.json 2>/dev/null | tail -1"
        out = ssh("sudo sh -c " + shlex.quote(inner))
        if out.strip():
            return out.strip()[:-5]
        if time.time() - t0 > wait:
            sys.exit(f"session {sid}: no recording found")
        time.sleep(5)


def file_chunks(path: str) -> list[bytes]:
    """Decode any audio/video to 16 kHz mono and cut 2-4 s voiced chunks (simple energy gate)."""
    import array, math
    pcm = subprocess.run(["ffmpeg", "-loglevel", "error", "-i", path, "-vn", "-ac", "1", "-ar", "16000", "-f", "s16le", "-"],
                         capture_output=True).stdout
    a = array.array("h", pcm)
    fr = 320
    rms = [math.sqrt(sum(x * x for x in a[i:i + fr]) / fr) for i in range(0, len(a) - fr, fr)]
    if not rms:
        return []
    gate = max(sorted(rms)[len(rms) // 3] * 3, 500)
    chunks, cur, gap = [], array.array("h"), 0
    for i, r in enumerate(rms):
        if r > gate:
            cur.extend(a[i * fr:(i + 1) * fr]); gap = 0
        else:
            gap += 1
        if (gap > 15 and len(cur) >= 1.5 * 16000) or len(cur) >= 4 * 16000:
            chunks.append(cur.tobytes()); cur = array.array("h")
    if len(cur) >= 1.5 * 16000:
        chunks.append(cur.tobytes())
    return chunks


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list")
    r = sub.add_parser("recent"); r.add_argument("-n", type=int, default=15)
    a = sub.add_parser("add"); a.add_argument("id"); a.add_argument("--name"); a.add_argument("--role", default=None)
    a.add_argument("--rec", action="append", default=[]); a.add_argument("--file", action="append", default=[])
    a.add_argument("--session", action="append", default=[])
    ro = sub.add_parser("role"); ro.add_argument("id"); ro.add_argument("role", choices=["admin", "trusted", "guest", "pending"])
    rm = sub.add_parser("remove"); rm.add_argument("id"); rm.add_argument("--last", action="store_true")
    c = sub.add_parser("check"); c.add_argument("--rec", action="append", default=[]); c.add_argument("--file", action="append", default=[])
    o = ap.parse_args()

    if o.cmd == "list":
        for k, p in api("GET", "/voices").items():
            print(f"{k:10s} {p['display']:12s} {p['role']:8s} {p['samples']} samples")
    elif o.cmd == "recent":
        out = ssh(f"sudo sh -c 'cd {RECS} && for f in $(ls -1 *.json 2>/dev/null | tail -{o.n}); do echo \"$f $(cat $f)\"; done'")
        for line in out.splitlines():
            f, _, js = line.partition(" ")
            try:
                m = json.loads(js)
            except Exception:
                continue
            s = m.get("speaker") or {}
            who = f"{s.get('status')} {s.get('name') or ''} {s.get('score', '')}".strip() if s else "—"
            print(f"{f[:-5]}  [{who}]  {' / '.join(m.get('user') or [])[:90]}")
    elif o.cmd in ("add", "check"):
        recs = list(o.rec) + [session_ts(sid) for sid in getattr(o, "session", [])]
        samples = [(f"rec {ts}", rec_pcm(ts)) for ts in recs]
        for f in o.file:
            samples += [(f"file {os.path.basename(f)}#{i}", x) for i, x in enumerate(file_chunks(f))]
        if not samples:
            sys.exit("no audio")
        for src, x in samples:
            res = api("POST", "/identify", x)
            line = f"{src}: {res.get('status')} {res.get('name')} {res.get('scores')}"
            if o.cmd == "add":
                if res.get("status") == "known" and res.get("speaker") not in (o.id, None):
                    print(line, "→ SKIP: sounds like someone already enrolled"); continue
                path = f"/enroll?name={q(o.id)}&src={q(src)}" + (f"&display={q(o.name)}" if o.name else "") + \
                       (f"&role={o.role}" if o.role else "")
                e = api("POST", path, x)
                line += f" → {'enrolled' if e.get('ok') else e}"
            print(line)
        if o.cmd == "add":
            p = api("GET", "/voices").get(o.id)
            if p:
                print(f"{o.id}: {p['display']}, role {p['role']}, {p['samples']} samples")
    elif o.cmd == "role":
        print(api("POST", f"/role?name={q(o.id)}&role={o.role}"))
    elif o.cmd == "remove":
        print(api("DELETE", f"/voices?name={q(o.id)}" + ("&last=1" if o.last else "")))


if __name__ == "__main__":
    main()
