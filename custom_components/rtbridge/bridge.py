"""Sessions: wake word on the Voice PE → OpenAI Realtime conversation, with HA as a tool."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from dataclasses import dataclass
from functools import partial

import aiohttp
import numpy as np
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.components import zeroconf
from homeassistant.components.homeassistant.exposed_entities import async_should_expose
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.network import get_url
from homeassistant.helpers.service import async_get_all_descriptions

from .chime import ChimeFinder, cut_end
from .const import (DEFAULT_COMMAND_AGENT, DEFAULT_IDLE_TIMEOUT, DEFAULT_INSTRUCTIONS, DEFAULT_LANGUAGE, DEFAULT_PERSONA, TOOL_RULES,
                    OPT_END_AFTER_ACTION, DEFAULT_END_AFTER_ACTION, OPT_AGC, DEFAULT_AGC, OPT_RECORD, DEFAULT_RECORD, OPT_AGC_LEVEL, DEFAULT_AGC_LEVEL, OPT_NS_LEVEL, DEFAULT_NS_LEVEL,
                    DEFAULT_MAX_SESSION, DEFAULT_MIC_GAIN, DEFAULT_MODEL, DEFAULT_VAD_EAGERNESS, DEFAULT_VOICE,
                    CONF_API_KEY, CONF_HOST, CONF_NOISE_PSK, OPT_AUDIO_BASE_URL, OPT_COMMAND_AGENT, OPT_GREETING,
                    OPT_HA_TOOL, OPT_IDLE_TIMEOUT, OPT_ECHO_GUARD, DEFAULT_ECHO_GUARD, DEFAULT_GREETING, OPT_TURN_STALL, DEFAULT_TURN_STALL, OPT_PLAYBACK_DUCK, DEFAULT_PLAYBACK_DUCK, OPT_START_MUTE, DEFAULT_START_MUTE, OPT_INSTRUCTIONS, OPT_LANGUAGE, OPT_MAX_SESSION, OPT_MIC_GAIN,
                    OPT_MODEL, OPT_VAD_EAGERNESS, OPT_VOICE, STREAM_PATH)
from .device import VoicePE
from .ears import WAKE_COST, StopEar, hear, wake_cost
from .hermes import (DELIVERED, FAILED, REPORT_BUDGET, REPORT_DELAYS, VOICE_BUDGET, VOICE_DELAYS,
                     deliver)
from .http import Stream, new_stream
from .openai_rt import RealtimeSession
from .stop_test import StopTest, arm as arm_stop_test, wants_test
from .transcript import ECHO, EMPTY, FRAGMENT, classify, is_stop, says, stop_in, word_count
from .wake_clip import WakeClip, guess, save as save_wake_clip

log = logging.getLogger(__name__)
MIC_RATE, OAI_RATE = 16000, 24000

TOOL_END = {
    "type": "function", "name": "end_conversation",
    "description": "Завершить голосовую сессию и перевести колонку в режим ожидания ключевого слова. "
                   "Вызывай ТОЛЬКО если пользователь ЯВНО попрощался («пока», «спасибо, всё») или попросил остановиться "
                   "(«стоп», «хватит», «отстань», «отбой», «замолчи»). Никогда не вызывай при пустой или неразборчивой реплике. "
                   "Попрощались — сначала коротко попрощайся; попросили остановиться — вызови сразу, не говоря ни слова.",
    "parameters": {"type": "object", "properties": {
        "quote": {"type": "string", "description": "дословные слова пользователя, которыми он попрощался"}},
        "required": ["quote"]},
}
TOOL_CLIMATE = {
    "type": "function", "name": "climate_control",
    "description": "Кондиционер / климат (сущности climate из списка): включить (режим cool по умолчанию, heat — "
                   "только если попросили греть), выключить, задать температуру или режим. Для кондиционеров "
                   "используй ТОЛЬКО этот инструмент, не home_assistant.",
    "parameters": {"type": "object", "properties": {
        "name": {"type": "string", "description": "точное имя климат-устройства из списка, например «Кондиционер»"},
        "action": {"type": "string", "enum": ["turn_on", "turn_off", "set_temperature", "set_mode"]},
        "mode": {"type": "string", "enum": ["cool", "heat", "auto", "dry", "fan_only"],
                 "description": "режим для turn_on/set_mode (по умолчанию cool)"},
        "temperature": {"type": "number", "description": "целевая температура в °C для set_temperature"}},
        "required": ["name", "action"]},
}
TOOL_DEVICE = {
    "type": "function", "name": "device_control",
    "description": "Включить/выключить ОДНО конкретное устройство из списка по его точному имени (свет, "
                   "розетка, выключатель, хелпер, медиаплеер). Надёжнее, чем home_assistant, когда пользователь "
                   "назвал устройство. Для «весь свет в комнате», таймеров, сцен и вопросов используй home_assistant.",
    "parameters": {"type": "object", "properties": {
        "name": {"type": "string", "description": "точное имя или алиас устройства из списка"},
        "action": {"type": "string", "enum": ["turn_on", "turn_off", "toggle", "press"],
                   "description": "press — нажать кнопку или запустить скрипт"}},
        "required": ["name", "action"]},
}
# Scripts prepared by Hermes: every HA script whose object_id starts with HERMES_SCRIPT_PREFIX becomes
# a tool of its own, re-read at the start of each voice session (no restart needed). The script's
# description tells the model when to use it; its fields become the tool parameters.
HERMES_SCRIPT_PREFIX = "hermes_"
HERMES_SCRIPT_TOOL_PREFIX = "hs_"
MAX_HERMES_SCRIPTS = 20


def _field_schema(field: dict) -> dict:
    sel = field.get("selector") or {}
    desc = " ".join(x for x in (field.get("name"), field.get("description")) if x) or "значение"
    if field.get("example") is not None:
        desc += f" (например: {field['example']})"
    if "number" in sel:
        return {"type": "number", "description": desc}
    if "boolean" in sel:
        return {"type": "boolean", "description": desc}
    if "select" in sel and isinstance((sel.get("select") or {}).get("options"), list):
        opts = [o if isinstance(o, str) else o.get("value") for o in sel["select"]["options"]]
        return {"type": "string", "enum": [o for o in opts if o], "description": desc}
    return {"type": "string", "description": desc}


async def hermes_script_tools(hass: HomeAssistant) -> list[dict]:
    """Build realtime tools from script.hermes_* (alias + description + fields)."""
    ids = sorted(st.object_id for st in hass.states.async_all("script")
                 if st.object_id.startswith(HERMES_SCRIPT_PREFIX) and st.state != "unavailable")
    if not ids:
        return []
    try:
        descr = (await async_get_all_descriptions(hass)).get("script", {})
    except Exception as e:  # noqa: BLE001
        log.warning("hermes scripts: descriptions failed: %s", e)
        descr = {}
    tools = []
    for oid in ids[:MAX_HERMES_SCRIPTS]:
        d = descr.get(oid) or {}
        st = hass.states.get(f"script.{oid}")
        title = d.get("name") or (st.attributes.get("friendly_name") if st else oid)
        fields = d.get("fields") or {}
        tools.append({
            "type": "function", "name": (HERMES_SCRIPT_TOOL_PREFIX + oid[len(HERMES_SCRIPT_PREFIX):])[:64],
            "description": (f"Скрипт от Гермеса «{title}». {d.get('description') or ''} "
                            "Вызывай молча, без вступительных фраз; после запуска скажи только «Готово».").strip(),
            "parameters": {"type": "object",
                           "properties": {k: _field_schema(v) for k, v in fields.items()},
                           "required": [k for k, v in fields.items() if v.get("required")]},
        })
    return tools

TOOL_HA = {
    "type": "function", "name": "home_assistant",
    "description": "Умный дом Home Assistant: включить/выключить/настроить свет, розетки, климат, шторы, медиа, "
                   "сцены, таймеры, узнать состояние датчиков и устройств. Передай просьбу пользователя одной "
                   "русской фразой в повелительном наклонении или вопросом, например «включи свет на кухне», "
                   "«поставь таймер на 5 минут», «какая температура в спальне». Ответ перескажи коротко.",
    "parameters": {"type": "object", "properties": {
        "command": {"type": "string", "description": "команда или вопрос для умного дома, по-русски"}},
        "required": ["command"]},
}

# Hand-off to the main Hermes agent (default profile chat «🚗 Дорога и дела») via the HA
# rest_command.hermes_trip webhook. Hermes handles to-dos, reminders and long tasks, then answers
# by voice on this speaker (ha_say.py --reply) or in Telegram.
TOOL_HERMES = {
    "type": "function", "name": "hermes",
    "description": "Передать задачу главному ассистенту Гермесу. Используй для всего, что НЕ про управление "
                   "умным домом: напомнить о чём-то, записать дело или покупку в список, что осталось сделать, "
                   "планы, заказы, поиск информации, любые длинные или многошаговые задачи, а также если "
                   "команду не получилось выполнить другими инструментами. Вызывай СРАЗУ, ничего не говоря "
                   "до вызова. Если результат ok=true, скажи только «Передала Гермесу!» — ни слова больше, после "
                   "этого колонка сама отключится. Если ok=false, задача НЕ передана: скажи фразу из поля say.",
    "parameters": {"type": "object", "properties": {
        "task": {"type": "string", "description": "задача полностью, со всеми деталями, которые назвал пользователь"}},
        "required": ["task"]},
}


def _stem_pattern(word: str) -> str:
    """Regex matching Russian declensions of `word`: keep the first len-2 letters (min 3), allow any tail."""
    w = word.lower().replace("ё", "е")
    keep = max(3, len(w) - 2) if len(w) > 3 else len(w)
    # a declension adds at most ~3 letters; an open tail let «телек» swallow «Телевизор»
    return re.escape(w[:keep]) + r"[\w-]{0,3}"


def normalize_areas(command: str, area_names: list[str]) -> str:
    """«включи свет на кухне» → «включи свет на Кухня».

    HA's Russian intents match area names literally (`[в|на] {area}`), without morphology, so a
    declined form never hits the area. Replace any declined form of a known area with its exact
    name (longest names first so «Задний двор» wins over «Двор»)."""
    out = command.replace("ё", "е")
    for name in sorted(area_names, key=len, reverse=True):
        words = name.split()
        if not words:
            continue
        pat = r"\b" + r"\s+".join(_stem_pattern(w) for w in words) + r"\b"
        out = re.sub(pat, name, out, flags=re.IGNORECASE)
    return out


def exposed_inventory(hass: HomeAssistant, limit: int = 120, dup_names: set[str] | None = None) -> str:
    """One line per entity exposed to Assist: «Имя (домен, зона) [алиасы]». Lets the model phrase
    commands with the exact names HA matches literally, instead of guessing declensions."""
    areas = {a.id: a.name for a in ar.async_get(hass).async_list_areas()}
    ent_reg, dev_reg = er.async_get(hass), dr.async_get(hass)
    lines = []
    for state in hass.states.async_all():
        eid = state.entity_id
        domain = eid.split(".")[0]
        if domain in ("update", "event", "number", "select", "device_tracker"):
            continue
        if not async_should_expose(hass, "conversation", eid):
            continue
        ent = ent_reg.async_get(eid)
        area_id = (ent.area_id if ent else None) or (dev_reg.async_get(ent.device_id).area_id if ent and ent.device_id and dev_reg.async_get(ent.device_id) else None)
        name = state.name
        if domain in ("sensor", "binary_sensor"):
            # read-only, with the current value: lets the model answer «какая температура» directly
            if state.state in ("unknown", "unavailable", ""):
                continue
            unit = state.attributes.get("unit_of_measurement", "")
            lines.append(f"датчик «{name}» ({areas.get(area_id, 'без зоны')}): {state.state} {unit}".rstrip())
            continue
        if domain in ("button", "script"):
            dev = dev_reg.async_get(ent.device_id) if ent and ent.device_id else None
            ctx = f", устройство «{dev.name_by_user or dev.name}»" if dev else ""
            aliases = sorted(a for a in ((ent.aliases if ent else None) or ()) if isinstance(a, str)) if ent else []
            line = (f"кнопка «{name}»{ctx} — device_control(name, press)" if domain == "button"
                    else f"скрипт «{name}» — device_control(name, press)")
            if aliases:
                line += " алиасы: " + ", ".join(aliases)
            if state.state == "unavailable":
                line += " [сейчас недоступна]"
            lines.append(line)
            continue
        aliases = sorted(a for a in (ent.aliases or ()) if isinstance(a, str)) if ent else []
        if domain == "scene":
            line = f"сцена «{name}» ({areas.get(area_id, 'без зоны')}) — только «активируй сцену {name}»"
        elif domain in ("automation", "script"):
            line = f"{domain} «{name}» ({areas.get(area_id, 'без зоны')})"
        else:
            line = f"{name} ({domain}, {areas.get(area_id, 'без зоны')}) сейчас: {state.state}"
            if dup_names and name.lower() in dup_names:
                line += f" — имя не уникально, обязательно добавляй зону: «включи {name} в {areas.get(area_id, '…')}»"
        if aliases:
            line += " алиасы: " + ", ".join(aliases)
        lines.append(line)
        if len(lines) >= limit:
            break
    return "\n".join(sorted(lines))


def exposed_names(hass: HomeAssistant) -> tuple[list[str], set[str]]:
    """Exact names + aliases of exposed entities, and the set of names used by more than one entity."""
    ent_reg = er.async_get(hass)
    names: list[str] = []
    seen: dict[str, int] = {}
    for state in hass.states.async_all():
        eid = state.entity_id
        if eid.split(".")[0] in ("sensor", "binary_sensor", "update", "button", "event", "number", "select", "device_tracker"):
            continue
        if not async_should_expose(hass, "conversation", eid):
            continue
        ent = ent_reg.async_get(eid)
        for n in [state.name] + [a for a in ((ent.aliases if ent else None) or ()) if isinstance(a, str)]:
            if n:
                seen[n.lower()] = seen.get(n.lower(), 0) + 1
                # scene/script/automation names are often verb phrases («Выключить кондиционер»);
                # stem-matching them would rewrite the command's own verb — keep them out
                if eid.split(".")[0] not in ("scene", "script", "automation"):
                    names.append(n)
    dups = {n for n, c in seen.items() if c > 1}
    return names, dups


def normalize_names(command: str, names: list[str]) -> str:
    """«включи люстру» → «включи Люстра»: declined forms of exposed entity names → exact names
    (HA matches names literally). Multi-word names are matched word by word by stem."""
    out = command.replace("ё", "е")
    for name in sorted(set(names), key=len, reverse=True):
        words = name.replace("ё", "е").split()
        if not words or all(len(w) < 4 for w in words):
            continue   # too short to stem safely («1», «ТВ»)
        pat = r"\b" + r"\s+".join(_stem_pattern(w) if len(w) >= 4 else re.escape(w.lower()) for w in words) + r"\b"
        out = re.sub(pat, name, out, flags=re.IGNORECASE)
    return out


_ACTION_RE = re.compile(
    r"включ|выключ|\bключ|\bвкл|\bвыкл|погрей|нагре|охлади|вруб|выруб|отключ|подключ|зажг|зажж|погас|запус|останов|нажм|нажат|"
    r"откро|закро|подним|опуст|постав|ставь|установ|сделай|выстав|активир|переключ|прибав|убав|"
    r"сильнее|слабее|тише|громче|тепле|холодн|темнее|ярче|градус|режим|охлад|обогре|разбуд|усып|"
    r"скольк|какая|какой|как |что |где |есть ли|сколько|покажи|скажи|темпер|влажн|состоян|статус|провер"
)


def _polarity(text: str) -> str | None:
    """'on' / 'off' if the text clearly asks for exactly one of them, else None."""
    on = re.search(r"(?<!вы)включ|\bвкл\b|зажг|зажж|вруб|подключ", text)
    off = re.search(r"выключ|\bвыкл\b|погас|выруб|отключ", text)
    if bool(on) == bool(off):
        return None
    return "on" if on else "off"


def _quote_in(quote: str, text: str) -> bool:
    """True if a meaningful word of the quoted farewell appears in the transcript text."""
    t = text.lower().replace("ё", "е")
    return any(w.strip(",.!?") in t for w in quote.lower().replace("ё", "е").split() if len(w.strip(",.!?")) > 2)


def _fir_lowpass(taps: int, cutoff: float) -> np.ndarray:
    """Windowed-sinc low-pass; cutoff relative to the sample rate (0.5 = Nyquist)."""
    n = np.arange(taps) - (taps - 1) / 2
    h = 2 * cutoff * np.sinc(2 * cutoff * n)
    h *= np.hamming(taps)
    return (h / h.sum()).astype(np.float32)


_UP, _DOWN = 3, 2                       # 16 kHz → 48 kHz → 24 kHz
_FIR = _fir_lowpass(60, 0.5 / _UP * 0.92) * _UP   # cutoff just under 8 kHz at 48 kHz; x3 restores level


def resample_16k_to_24k(pcm: bytes, state: dict) -> bytes:
    """s16le 16 kHz → 24 kHz, polyphase-style: zero-stuff x3, FIR low-pass, take every 2nd sample.
    Continuous across chunks (FIR history and decimation phase are kept in `state`). Linear
    interpolation left imaging artefacts that cost the model intelligibility on marginal audio."""
    x = np.frombuffer(pcm, dtype=np.int16).astype(np.float32)
    if len(x) == 0:
        return b""
    up = np.zeros(len(x) * _UP, dtype=np.float32)
    up[::_UP] = x
    hist = state.get("hist")
    if hist is None:
        hist = np.zeros(len(_FIR) - 1, dtype=np.float32)
    sig = np.concatenate([hist, up])
    y = np.convolve(sig, _FIR, mode="valid")          # len == len(up)
    state["hist"] = sig[-(len(_FIR) - 1):]
    phase = state.get("phase", 0)
    out = y[phase::_DOWN]
    state["phase"] = (phase - len(y)) % _DOWN
    return np.clip(out, -32768, 32767).astype(np.int16).tobytes()


WAKE_MUTE = 0.0   # fixed mute after session start (the chime is found and cut by ChimeFinder instead)
HOLD_S = 1.3      # s of feed held back at session start so the chime can be located before anything is sent
# Cut up to 0.24 s after the matched start, plus the ringing if the user is not talking yet (cut_end). Cutting the whole chime + 60 ms ate the first sound of a quick «Включи…» (→ «Ключи»).
CHIME_MUTE_S = 0.24
SPEAKER_ID_URL = "http://127.0.0.1:10410"   # speaker-id container on the Pi (sherpa-onnx CAM++), see speaker_id/
SPK_VOICED_S = 2.0    # s of voiced user audio sent for identification (2 s gave 0.62-0.72 for Roman, TV ≤ 0.45)
SPK_RMS = 700
# Second pass: if the 2 s result is not a confident «known», identify again on up to 4 s of voiced audio
# (offline: Roman 2 s 0.51-0.62 → 4 s 0.65-0.75 on the weak cases; TV rises too, up to 0.45 at 4 s, so the
# second pass needs ≥ 0.50 to count as «known»).
SPK_PASS2_S, SPK_PASS2_KNOWN, SPK_PASS2_GROW_S = 4.0, 0.50, 0.6
# Self-learning: a session that identified a known person with low confidence, clearly apart from everyone else,
# and did something real (a tool ran) adds its voiced audio to that person's samples (night voice, distance…).
SPK_LEARN_MIN, SPK_LEARN_MAX, SPK_LEARN_MARGIN = 0.30, 0.60, 0.20         # int16 RMS above which a 20 ms frame counts as voiced (after the AGC)
CONTEXT_S = 120.0     # the previous conversation is passed to the next one if it ended less than this ago
NO_VOICE_S = 3.5      # s after the wake word with no speech → false wake (real requests start within 2.8 s)
NO_VOICE_READY_S = 1.5   # … but at least this long after OpenAI connected and got the held audio
ECHO_TAIL_S = 0.4       # speech that begins this soon after playback is still the speaker's own voice
REPLY_HOLD_S = 1.5      # max wait for the transcript before answering speech heard over our own voice
ECHO_WAIT_S = 4.0       # max wait for the transcript of speech heard over the confirmation
TRANSCRIPT_WAIT_S = 1.5  # speech just stopped: its transcript may still be on the way
STRANGER_IDLE_S = 3.0    # silence limit when neither the voice nor any action says it is a real request
WAKE_NAME = "Sun"       # «солнце моё» in the firmware: the only wake word the recogniser on the Pi can confirm
WAKE_VERDICT_S = 2.5    # max s for that (0.6 usually, 1.9 with a firmware that sends the clip from its beginning)
ANNOUNCE_S = 1.0        # … but the TV must not talk over a command for longer than this
WAKE_REPEAT_S = 10.0    # the wake word again so soon after a refusal is a person: a film does not insist
CHIME_FADE_S = 0.03   # fade the user's audio back in instead of a hard zero → speech edge


@dataclass
class Utterance:
    """What was going on when the VAD heard speech begin; the transcript comes seconds later."""
    started: float
    overlapped: bool          # the device was playing: most likely its own voice
    agent_text: str           # what it was saying
    agent_unfinished: bool    # … and that text was still on its way
    done: bool = False        # transcript received


class Session:
    def __init__(self, bridge: "RtBridge", conversation_id: str, wake_word: str | None):
        self.b = bridge
        self.id = conversation_id or f"s{int(time.time())}"
        self.wake_word = wake_word
        self.wake_clip = WakeClip()       # what the wake word model heard: to check it now, and for retraining on false wakes
        self.wake_ok = False              # it was «солнце моё»; until then nothing is sent out and the TV plays on
        self.wake_cost: float | None = None   # how far from it (see ears.py), None = not checked
        self.wake_heard = ""              # what was said there
        self.announced = False            # automations know about this conversation
        self.ear = StopEar(bridge.hear, self._on_words)
        self.t0 = time.monotonic()
        self.ready_at = float("inf")      # when the OpenAI session became ready
        self.ending = False
        self.stream: Stream | None = None
        self.oai: RealtimeSession | None = None
        self.rs_state: dict = {}
        self.pending: list[bytes] = []
        self.user_text: list[str] = []
        self.ha_conversation_id: str | None = None
        self.pending_end: str | None = None   # end the session once the confirmation has played
        self.pending_end_at = 0.0
        self.pending_end_audio_at = 0.0
        self.pending_end_force = False        # hand-off to Hermes: end even if the echo looks like speech
        self.last_user_text_at = 0.0
        self.last_user_nwords = 0
        self.last_agent_text = ""
        self.first_audio_at = 0.0         # when the agent was first heard in this session
        self.history: list[str] = []     # «Роман: …» / «Ты: …» / «Ты вызвала …» → context for the next session
        self.spk_buf = bytearray()        # voiced ch0 audio for speaker identification
        self.spk_task: asyncio.Task | None = None
        self.spk_task2: asyncio.Task | None = None
        self.spk_pass1_len = 0
        self.speaker: dict | None = None  # speaker-id result: status known/unsure/stranger, name, score
        self.did_action = False           # a tool other than end_conversation ran (the user really talked to us)
        self.utterances: dict[str, Utterance] = {}   # by OpenAI item id
        self.utterance: Utterance | None = None      # the latest one
        self._stop_task: asyncio.Task | None = None  # not in _tasks: end() cancels those
        self.held_reply: list[bytes] = []            # its answer, while it may still turn out to be an echo
        self.agc_env = 8000.0            # ch0 (XMOS AGC) speech sits around 0.25-0.9 FS; start near x2
        self.agc_gain = self.b.mic_gain
        self.noise_floor = 32767.0
        self.feed_path = ""
        self.hold: list[bytes] | None = []
        self.rec = None
        self._speex = None
        self._speex_buf = b""
        self.mic_chunks = 0
        self.mute_until = 0.0     # echo guard: ignore the mic for the first moments of each announcement
        self._tasks: list[asyncio.Task] = []

    async def start(self):
        self.b.dev.session_begin()
        self._tasks.append(asyncio.create_task(self._run_safe()))
        self._tasks.append(asyncio.create_task(self._watchdog()))
        self._tasks.append(asyncio.create_task(self._check_wake()))

    async def _run_safe(self):
        try:
            await self._run()
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("session setup failed")
            self.b.dev.error("rtbridge", "session setup failed")
            await self.end("setup exception")

    async def _check_wake(self):
        """The wake word model also fires on ordinary speech (a film, people talking to each other), so what fired it is read
        by the recogniser on the Pi before anything else happens: the TV is paused and OpenAI hears the room only after a real
        «солнце моё». When the recogniser cannot tell (a button, no clip, no service), the wake counts as real."""
        loop = asyncio.get_running_loop()
        if self.wake_word == WAKE_NAME and loop.time() - self.b.refused_at < WAKE_REPEAT_S:
            log.info("wake word again right after a refusal: taken as real")
        elif self.wake_word == WAKE_NAME:
            announce = loop.call_later(ANNOUNCE_S, self._announce)
            try:
                self.wake_cost, self.wake_heard = await asyncio.wait_for(wake_cost(self.b.hear, self.wake_clip), WAKE_VERDICT_S)
                log.info("wake word: %r, %.1f from «солнце моё» (t=%.2fs)", self.wake_heard, self.wake_cost, time.monotonic() - self.t0)
            except Exception as e:  # noqa: BLE001
                log.info("wake word not checked: %s", str(e) or type(e).__name__)
            announce.cancel()
        if self.ending:
            return
        if self.wake_cost is None or self.wake_cost <= WAKE_COST:
            self.wake_ok = True
            self._announce()
            return
        self.b.refused_at = loop.time()
        for _ in range(25):               # the beginning of the clip is still on its way, and a false wake is worth keeping
            if self.wake_clip.pcm:
                break
            await asyncio.sleep(0.02)
        await self.end("false wake")

    def _announce(self):
        """rtbridge bypasses the Assist pipeline, so assist_satellite never goes «listening»: publish our own event for
        automations (pause the TV / music while the speaker listens)."""
        if not self.announced and not self.ending:
            self.announced = True
            self.b.hass.bus.async_fire("rtbridge_session", {"state": "listening", "session": self.id,
                                                            "wake_word": self.wake_word or ""})

    def _on_words(self, words: list, dur: float):
        """What the recogniser on the Pi heard in the last `dur` seconds of the feed. «Стоп» must work whoever else is talking,
        and OpenAI needs a pause after it and a clean voice."""
        word = stop_in(words, dur)
        if word is None or self.ending or self._stop_task:
            return
        if self.b.dev.recently_playing(dur + 1.0) and says(self._own_words(), word):       # + what still sounds after «idle»
            log.info("our own «%s» ignored", word)
            return
        log.info("«%s» heard on the Pi: %r", word, " ".join(w for w, _, _ in words))
        self._stop_task = asyncio.get_running_loop().create_task(self.end("stop word"))

    def _own_words(self) -> str:
        """What the speaker said last, or is saying now."""
        return f"{self.last_agent_text} {self.oai.saying if self.oai else ''}"

    async def on_audio(self, data: bytes, data2: bytes | None):
        """Session start: hold the first HOLD_S of the feed, find the wake chime in it (its offset
        varies with the ring-buffer pre-roll, 0.5-0.9 s), zero it, then push the held audio through
        the normal path. A fixed mute either let the chime through or ate the user's first word."""
        if self.wake_clip.add(data, data2):
            return
        if self.hold is not None:
            self.mic_chunks += 1
            if data:
                self.hold.append(data)
            held = sum(len(c) for c in self.hold) / (2 * MIC_RATE)
            if held < HOLD_S or not self.wake_ok or self.oai is None or not self.oai.ready.is_set():
                return
            raw, self.hold = b"".join(self.hold), None
            self.ready_at = time.monotonic()
            pcm = np.frombuffer(raw, dtype=np.int16).copy()
            found = self.b.chime.find(pcm) if self.b.chime else None
            if found:
                start, score = found
                # Muted from the very beginning of the feed: the match lands 0.05-0.25 s after the real
                # start of the chime, and its loud head went through in every session (it also drove
                # the AGC down for the first words). Before the chime there is only the wake word.
                s1 = cut_end(pcm, int((start + min(CHIME_MUTE_S, self.b.chime.length)) * MIC_RATE))
                pcm[:s1] = 0
                fade = int(CHIME_FADE_S * MIC_RATE)
                if 0 < s1 < len(pcm):
                    seg = pcm[s1:s1 + fade].astype(np.float32)
                    pcm[s1:s1 + len(seg)] = (seg * np.linspace(0.0, 1.0, len(seg))).astype(np.int16)
                if s1 > len(pcm):
                    self.mute_until = time.monotonic() + (s1 - len(pcm)) / MIC_RATE
                log.info("wake chime found at %.2f s of the feed (score %.2f) — muted up to %.2f s", start, score, s1 / MIC_RATE)
            else:
                log.info("wake chime not found in the first %.1f s of the feed", held)
            raw = pcm.tobytes()
            for i in range(0, len(raw), 1024):
                await self._feed(raw[i:i + 1024], None)
            return
        self.mic_chunks += 1
        await self._feed(data, data2)

    async def _feed(self, data: bytes, data2: bytes | None):
        """Mic feed for the model. Two channels arrive from the device: ch0 = the XMOS pipeline's
        ASR output (AEC+IC+NS+AGC — what Home Assistant's own STT uses, good far-field level) and
        ch1 = the same without AGC (very quiet: a voice at 2 m is ~50 LSB, but it carries almost no
        residual of the device's own voice). ch0 leaks our playback back at -10 dB and tripped the
        VAD, so: ch0 while the device is silent, ch1 (fixed gain, ducked) while it is speaking."""
        if not data and not data2:
            return
        now = time.monotonic()
        # The feed opens with the wake chime inside the ring-buffer pre-roll (firmware starts the
        # stream 100 ms after the chime): mute it so neither the AGC nor the VAD sees it.
        muted = now < self.mute_until or now - self.t0 < max(self.b.start_mute, WAKE_MUTE)
        playing = self.stream is not None and self.b.dev.recently_playing(1.0)   # + reverb tail of «Готово»
        use_ch1 = playing and bool(data2) and (not data or len(data2) == len(data))
        if not data and not use_ch1:
            return                            # the firmware sends a ch1-only message when only its ring buffer is full
        path = "mute" if muted else "ch1" if use_ch1 else "ch0"
        if path != self.feed_path:
            log.info("mic feed → %s (t=%.2fs, playing=%s)", path, now - self.t0, playing)
            self.feed_path = path
        if muted:
            data = bytes(len(data) or len(data2))   # echo guard at announcement start / wake chime
            self.agc_env = 8000.0             # the chime's residual must not set the AGC envelope
        elif use_ch1:
            x = np.frombuffer(data2, dtype=np.int16).astype(np.float32) * self.b.mic_gain * self.b.playback_duck
            data = np.clip(x, -32768, 32767).astype(np.int16).tobytes()
        elif self.b.agc:
            data = self._agc(data)            # gentle AGC on top of the XMOS AGC (x1..x8)
        if path == "ch0" and self.spk_task2 is None and len(self.spk_buf) < SPK_PASS2_S * MIC_RATE * 2:
            self._spk_collect(data)
        self.ear.feed(data)
        if self.b.record:
            self._record(data)
        pcm24 = resample_16k_to_24k(data, self.rs_state)
        if self.oai is None or not self.oai.ready.is_set():
            self.pending.append(pcm24)
            return
        if self.pending:
            # Everything captured before OpenAI was ready (0.9-1.8 s): the firmware starts the mic
            # 800 ms after the chime, so this is the user's first words, not the chime. Keeping only
            # the last 0.3 s turned «Выключи телек» into «Челек» or nothing at all.
            for p in self.pending:
                await self.oai.send_audio(p)
            self.pending.clear()
        await self.oai.send_audio(pcm24)

    def _agc(self, data: bytes) -> bytes:
        """Gentle AGC on top of the XMOS one (ch0). Instant attack from the chunk's own peak, slow
        release (~3 s). Two caps keep it from turning the room into "speech": the gain never exceeds
        agc_max (x3) and never lifts the tracked noise floor above -22 dBFS — an earlier x12 version
        brought the noise between utterances to full scale and OpenAI's server VAD then kept the
        turn open for 40 s. The model hears a command fine down to -26 dBFS peaks, so little gain
        is needed; the AGC only evens out near/far speakers."""
        x = np.frombuffer(data, dtype=np.int16).astype(np.float32)
        if len(x) == 0:
            return data
        peak = float(np.abs(x).max())
        if peak == 0:
            return data                       # muted chime: digital silence says nothing about the room
        if peak < self.noise_floor:
            self.noise_floor = max(peak, 1.0)                   # fast down …
        else:
            self.noise_floor = self.noise_floor * 0.998 + peak * 0.002   # … slow up (~15 s)
        if peak > 25:
            self.agc_env = peak if peak > self.agc_env else self.agc_env * 0.99 + peak * 0.01
        target = 0.7 * 32767
        noise_cap = 0.08 * 32767 / self.noise_floor
        self.agc_gain = max(self.b.agc_min, min(self.b.agc_max, target / max(self.agc_env, 1.0), noise_cap))
        return np.clip(x * self.agc_gain, -32768, 32767).astype(np.int16).tobytes()

    def _enhance(self, data: bytes) -> bytes:
        """HA's assist_pipeline audio enhancer: speex AGC (auto_gain 0-31 → x300) + noise suppression
        (0-4 → x-15), on 10 ms frames. The fixed gain alone left far-field speech at -30 dBFS, which
        the server VAD never picked up; speex brings it to a steady level like HA does for Assist."""
        if self._speex is None:
            try:
                from pyspeex_noise import AudioProcessor
                self._speex = AudioProcessor(self.b.agc_level * 300, self.b.ns_level * -15)
            except Exception as e:   # not available (standalone) → fall back to the simple AGC
                log.warning("pyspeex_noise unavailable (%s); using the simple AGC", e)
                self._speex = False
        if self._speex is False:
            return data
        buf = self._speex_buf + data
        out = bytearray()
        n = (len(buf) // 320) * 320
        for i in range(0, n, 320):
            out += self._speex.Process10ms(buf[i:i + 320]).audio
        self._speex_buf = buf[n:]
        return bytes(out)

    def _spk_collect(self, data: bytes):
        x = np.frombuffer(data, dtype=np.int16)
        for i in range(0, len(x) - 319, 320):
            f = x[i:i + 320]
            if np.sqrt(np.mean(f.astype(np.float32) ** 2)) > SPK_RMS:
                self.spk_buf += f.tobytes()
        if self.spk_task is None and len(self.spk_buf) >= SPK_VOICED_S * MIC_RATE * 2:
            self._spk_start()
        elif self.spk_task is not None and len(self.spk_buf) >= SPK_PASS2_S * MIC_RATE * 2:
            self._spk_pass2()

    def _spk_start(self):
        """Identify the speaker from the voiced audio collected so far (once per session)."""
        if self.spk_task is not None or len(self.spk_buf) < 0.8 * MIC_RATE * 2:
            return
        buf = bytes(self.spk_buf)
        self.spk_pcm = buf
        self.spk_pass1_len = len(buf)
        self.spk_task = asyncio.get_running_loop().create_task(self._spk_identify(buf))

    def _spk_needs_pass2(self) -> bool:
        s = self.speaker
        return s is None or s.get("status") != "known" or s.get("score", 0) < SPK_PASS2_KNOWN

    def _spk_pass2(self, force: bool = False):
        """Re-identify on more voiced audio when the first pass was not confident (once per session)."""
        if self.spk_task2 is not None or self.spk_task is None or not self.spk_task.done():
            return
        if not self._spk_needs_pass2():
            return
        grown = len(self.spk_buf) - self.spk_pass1_len
        if grown < SPK_PASS2_GROW_S * MIC_RATE * 2 and not (force and grown > 0.3 * MIC_RATE * 2):
            return
        buf = bytes(self.spk_buf)
        self.spk_task2 = asyncio.get_running_loop().create_task(self._spk_identify(buf, second=True))

    async def _spk_identify(self, buf: bytes, second: bool = False):
        try:
            http = async_get_clientsession(self.b.hass)
            async with http.post(SPEAKER_ID_URL + "/identify", data=buf,
                                 timeout=aiohttp.ClientTimeout(total=3)) as r:
                res = await r.json()
        except Exception as e:  # noqa: BLE001 - identification is optional
            log.info("speaker-id unavailable: %s", e)
            return
        prev = self.speaker
        if second:
            sc = res.get("score", 0)
            if prev and sc <= prev.get("score", 0):
                log.info("speaker pass 2: no better (%.2f ≤ %.2f, %.1fs)", sc, prev.get("score", 0), res.get("dur", 0))
                return
            # stricter «known» on longer audio (TV voices score higher on long chunks too)
            if res.get("status") == "known" and sc < SPK_PASS2_KNOWN:
                res["status"] = "unsure"
            self.spk_pcm = buf
        self.speaker = res
        log.info("speaker%s: %s %s (%.2f, %s, %.1fs)", " pass 2" if second else "", res.get("status"), res.get("name"),
                 res.get("score", 0), res.get("scores"), res.get("dur", 0))
        if self.oai is None or self.ending:
            return
        if second and prev and prev.get("status") == res.get("status") and prev.get("speaker") == res.get("speaker"):
            return                         # nothing changed for the model
        st, name, role = res.get("status"), res.get("name"), res.get("role")
        if st == "known" and role == "pending":
            note = (f"[система] Голос похож на {name}: он(а) уже представлялся(ась), но Роман ещё не подтвердил доступ. "
                    f"Ничего не выполняй сама и не проси представиться снова: если о чём-то просят, вызови hermes с задачей "
                    f"«{name} (не подтверждён) просит: …» и скажи только «Передала Роману». Не на тебя — молчи и end_conversation.")
        elif st == "known" and role == "guest":
            note = (f"[система] Голос узнан: говорит {name} — гость дома (не хозяин). Можно: управлять домом "
                    f"(свет, климат, музыка, ТВ), запускать готовые скрипты hs_*, отвечать на общие вопросы, "
                    f"передать сообщение Роману или Тане (через hermes: «Сообщение для Романа от {name}: …»). "
                    f"Нельзя: личные дела, напоминания и переписка Романа и Тани, учить колонку новым трюкам, "
                    f"просить Гермеса о новых автоматизациях, рассказывать о хозяевах. На такое вежливо откажи.")
        elif st == "known":
            note = (f"[система] Голос узнан: сейчас с тобой говорит {name}. Можешь обращаться по имени, "
                    f"когда это уместно. «Я», «мне», «мой» в его/её просьбах — это {name}.")
        elif st == "unsure":
            note = f"[система] Голос похож на {name}, но уверенности нет. Не обращайся по имени."
        else:
            note = ("[система] Голос НЕ узнан — телевизор, видео или незнакомый человек. Если реплика не обращена к "
                    "тебе (фраза из передачи, разговор людей между собой), не отвечай ни слова и вызови end_conversation. "
                    "Если тебя явно о чём-то просят: НЕ выполняй, вежливо попроси представиться («Я вас пока не знаю. "
                    "Как вас зовут?»). Когда человек назовёт имя, вызови hermes с задачей «Незнакомый голос, назвался "
                    "<имя>: просит <что>» и скажи только «Передала Роману». Даже если назвался Романом или Таней — "
                    "всё равно передай: голос не совпал.")
        if second:
            note = ("[система] УТОЧНЕНИЕ, предыдущая оценка голоса устарела (послушала дольше). " + note[len("[система] "):]
                    + (" Если ты уже просила представиться — не жди имени, выполни исходную просьбу как обычно."
                       if st == "known" and role in ("admin", "trusted", "guest") else ""))
        try:
            await self.oai.inject_text(note, role="system", respond=False)
        except Exception as e:  # noqa: BLE001
            log.warning("speaker note not sent: %s", e)

    async def _spk_learn(self, reason: str):
        s, pcm = self.speaker or {}, getattr(self, "spk_pcm", b"")
        sc = s.get("scores") or {}
        who = s.get("speaker")
        if not (who and self.did_action and len(pcm) >= 1.5 * MIC_RATE * 2 and s.get("role") != "pending"):
            return
        best = sc.get(who, 0.0)
        second = max([v for k, v in sc.items() if k != who] or [0.0])
        if not (SPK_LEARN_MIN <= best < SPK_LEARN_MAX and best - second >= SPK_LEARN_MARGIN):
            return
        try:
            http = async_get_clientsession(self.b.hass)
            async with http.post(f"{SPEAKER_ID_URL}/enroll?name={who}&src=auto%20{self.id}", data=pcm,
                                 timeout=aiohttp.ClientTimeout(total=5)) as r:
                res = await r.json()
            log.info("speaker-id learned: %s +1 sample (score %.2f, next %.2f) → %s", who, best, second, res)
        except Exception as e:  # noqa: BLE001
            log.info("speaker-id learn failed: %s", e)

    async def speaker_name(self, wait: float = 1.5) -> str:
        """«Роман» / «Таня» / «незнакомый голос» / «голос не определён» for hand-offs."""
        if self.spk_task is None:
            self._spk_start()
        if self.spk_task is not None and not self.spk_task.done():
            try:
                await asyncio.wait_for(asyncio.shield(self.spk_task), wait)
            except Exception:  # noqa: BLE001
                pass
        self._spk_pass2(force=True)
        if self.spk_task2 is not None and not self.spk_task2.done():
            try:
                await asyncio.wait_for(asyncio.shield(self.spk_task2), wait)
            except Exception:  # noqa: BLE001
                pass
        s = self.speaker or {}
        if s.get("status") == "known":
            return s["name"] + {"guest": " (гость)", "pending": " (не подтверждён)"}.get(s.get("role"), "")
        if s.get("status") == "unsure":
            return f"похоже, {s.get('name')}"
        if s.get("status") == "stranger":
            return "незнакомый голос"
        return "голос не определён"

    def _record(self, data: bytes):
        """Debug: dump the mic feed (after gain) to <config>/rtbridge_rec/<ts>.wav."""
        if self.rec is None:
            self.rec = bytearray()          # collected in memory, written at session end off the loop
        self.rec += data

    async def end(self, reason: str, hand_over: bool = False):
        """`hand_over`: the device goes on streaming, for the StopTest that follows."""
        if self.ending:
            return
        self.ending = True
        self.ear.close()
        log.info("session %s ending: %s (%.1fs, %d mic chunks)", self.id, reason, time.monotonic() - self.t0, self.mic_chunks)
        if self.stream:
            self.stream.close(discard=True)
        # The closed stream ends playback by itself (paced to real time); STOP is never sent — see
        # on_speech_started.
        if self.oai:
            await self.oai.close()
        if self.rec is not None:
            buf, self.rec = bytes(self.rec), None
            path = os.path.join(self.b.hass.config.path("rtbridge_rec"), time.strftime("%Y%m%d_%H%M%S") + ".wav")
            def _write():
                import wave
                os.makedirs(os.path.dirname(path), exist_ok=True)
                with wave.open(path, "wb") as w:
                    w.setnchannels(1); w.setsampwidth(2); w.setframerate(MIC_RATE); w.writeframes(buf)
            await self.b.hass.async_add_executor_job(_write)
            spk_pcm, meta = getattr(self, "spk_pcm", b""), {
                "session": self.id, "reason": reason, "speaker": self.speaker, "user": self.user_text[-6:],
                "agent": self.last_agent_text}

            def _write_spk():
                import wave
                if spk_pcm:
                    with wave.open(path[:-4] + "_spk.wav", "wb") as w:
                        w.setnchannels(1); w.setsampwidth(2); w.setframerate(MIC_RATE); w.writeframes(spk_pcm)
                with open(path[:-4] + ".json", "w") as f:
                    json.dump(meta, f, ensure_ascii=False)
            await self.b.hass.async_add_executor_job(_write_spk)
        await self._save_wake_clip(reason)
        await self._spk_learn(reason)
        if self.history:
            self.b.last_context = (time.monotonic(), self.history[-8:])
        if not hand_over:
            self.b.dev.session_end()
            if self.announced:
                self.b.hass.bus.async_fire("rtbridge_session", {"state": "idle", "session": self.id, "reason": reason,
                                                                 "heard_voice": bool(self.user_text),
                                                                 "speaker": (self.speaker or {}).get("name") or "",
                                                                 "speaker_status": (self.speaker or {}).get("status") or ""})
        for t in self._tasks:
            if t is not asyncio.current_task():
                t.cancel()

    async def _save_wake_clip(self, reason: str):
        if not self.b.record or not self.wake_clip.count:
            return                          # recording is off, or stock firmware / a button press
        pcm = self.wake_clip.pcm
        if pcm is None:
            log.info("wake clip incomplete, not saved")
            return
        meta = {"session": self.id, "wake_word": self.wake_word or "", "reason": reason,
                "guess": guess(self.did_action, self._maybe_false_wake(), reason,
                               None if self.wake_cost is None else self.wake_cost <= WAKE_COST),
                "heard": self.wake_heard, "cost": self.wake_cost,
                "speaker": self.speaker, "user": self.user_text[-6:]}
        try:
            path = await self.b.hass.async_add_executor_job(
                save_wake_clip, self.b.hass.config.path("wake_clips"), time.strftime("%Y%m%d_%H%M%S"), pcm, meta)
            log.info("wake clip saved: %s (%s)", path, meta["guess"])
        except OSError as e:
            log.warning("wake clip not saved: %s", e)

    def _maybe_false_wake(self) -> bool:
        """Something was heard, but nothing was done and the voice is not one of ours: TV or room noise.
        (Nothing heard at all is the NO_VOICE_S rule.)"""
        return bool(self.user_text) and not self.did_action and (self.speaker or {}).get("status") not in ("known", "unsure")

    async def _watchdog(self):
        while not self.ending:
            await asyncio.sleep(0.25)
            if time.monotonic() - self.t0 > self.b.max_session:
                await self.end("max session length"); return
            if self.oai and self.oai.ready.is_set():
                if self.oai.turn_stuck(self.b.turn_stall) or self.oai.turn_too_long(self.b.max_turn):
                    await self.oai.force_turn()
                # "Silence" = nobody is talking: not the user (VAD), not the model (response in
                # flight), not the speaker (playback, which lags the audio stream by seconds).
                # in_speech counts for up to max_turn: room noise can hold the server VAD in "speech"
                # indefinitely, and force_turn commits the turn at max_turn. (It used to be capped at
                # 6 s, below max_turn = 12 s: a 7-second sentence was cut off as «idle» mid-phrase.)
                speaking = self.oai.in_speech and (self.oai.speech_started_at is None
                                                   or time.monotonic() - self.oai.speech_started_at < self.b.max_turn + 1.0)
                busy = speaking or self.oai.response_active or self.oai.tool_busy or self.b.dev.playing
                quiet_since = max(self.oai.last_activity, self.b.dev.idle_since)
                limit = min(self.b.idle_timeout, STRANGER_IDLE_S) if self._maybe_false_wake() else self.b.idle_timeout
                if not busy and time.monotonic() - quiet_since > limit:
                    await self.end("idle"); return
                # False wake (often the TV's own voice): nobody has said a word NO_VOICE_S after the wake.
                # End early so the paused TV / music resumes quickly; VAD blips on noise must not hold it.
                if (not self.user_text and not self.oai.in_speech and not self.oai.response_active
                        and not self.oai.tool_busy and time.monotonic() - self.t0 > NO_VOICE_S
                        and time.monotonic() - self.ready_at > NO_VOICE_READY_S
                        and time.monotonic() - (self.oai.speech_stopped_at or 0.0) > TRANSCRIPT_WAIT_S):
                    await self.end("no voice"); return
                if self.oai.closed.is_set():
                    await self.end("openai connection closed"); return

    async def _run(self):
        dev, hass = self.b.dev, self.b.hass
        agent_text = {"cur": ""}

        def on_audio(pcm: bytes):
            if self._stop_task:
                return                           # already leaving
            u = self.utterance
            if u and (u.overlapped or self.b.stop_test) and not u.done and not self.oai.response_own:
                # An answer to what may be our own echo (or the request for the stop test): it is ready
                # ~0.3 s before the transcript that tells.
                if not self.held_reply:
                    self._tasks.append(asyncio.create_task(release_later(u)))
                self.held_reply.append(pcm)
                return
            play(pcm)

        async def release_later(u: Utterance):
            await asyncio.sleep(REPLY_HOLD_S)
            if self.utterance is u and not u.done:
                u.done = True                    # no transcript: better answer an echo than ignore a person
                release_reply()

        def release_reply():
            held, self.held_reply = self.held_reply, []
            for pcm in held:
                play(pcm)
            if held and not self.oai.response_active:
                self.stream.close()              # it had been generated in full while held

        def play(pcm: bytes):
            if self.stream is None or self.stream.closed:
                if self.pending_end and not self.pending_end_audio_at:
                    self.pending_end_audio_at = time.monotonic()   # the confirmation starts playing
                self.stream = new_stream(hass, OAI_RATE)
                self.first_audio_at = self.first_audio_at or time.monotonic()
                dev.agent_speaking(agent_text["cur"] or "…")
                dev.play_url(self.b.base_url + STREAM_PATH.format(sid=self.stream.id))
                self.mute_until = time.monotonic() + self.b.echo_guard
            self.stream.push(pcm)

        def on_audio_done():
            if self.stream and not self.held_reply:
                self.stream.close()

        def on_speech_started(item_id: str):
            self.held_reply = []
            self.utterance = self.utterances[item_id] = Utterance(
                time.monotonic(), self.stream is not None and dev.recently_playing(ECHO_TAIL_S),
                self.last_agent_text, self.oai.response_active)
            if self.stream and not self.stream.closed:
                self.stream.close(discard=True)      # EOF ends the paced stream within ~lead s
            # No media_player STOP: every STOP of a chunked stream the device was still reading has
            # ended in an interrupt-WDT crash in lwIP (select waiter signalled on a freed socket).
            dev.user_speaking()

        def on_user(t: str, item_id: str):
            log.info("USER:  %s", t); self.user_text.append(t)
            u = self.utterances.pop(item_id, None) or Utterance(time.monotonic(), False, self.last_agent_text, False)
            u.done = True
            kind = classify(t, u.agent_text, 0 < self.first_audio_at < u.started, u.overlapped)
            if kind in (ECHO, FRAGMENT):
                log.info("echo of the agent's own speech ignored: %r" if kind == ECHO
                         else "short fragment during playback ignored: %r", t)
                self.user_text.pop()
                drop_reply(item_id, forget=True)
                return
            if kind != EMPTY and is_stop(t):
                self._stop_task = asyncio.get_running_loop().create_task(self.end("stop word"))
                return
            if kind != EMPTY and self.b.stop_test and wants_test(t):
                self._stop_task = asyncio.get_running_loop().create_task(self.b.start_stop_test())
                return
            if kind != EMPTY:
                if u is self.utterance:
                    release_reply()
                self.last_user_text_at = time.monotonic()
                self._spk_start()
                self._spk_pass2(force=True)
                who = (self.speaker or {}).get("name") if (self.speaker or {}).get("status") == "known" else "Голос"
                self.history.append(f"{who}: {t.strip()}")
                self.last_user_nwords = word_count(t)
            elif self.oai is not None:
                # Empty transcript = a VAD blip (echo tail, noise). The model tends to answer it with
                # a hallucinated «Пока!» + end_conversation: cancel that response and drop its audio.
                drop_reply(item_id)

        def drop_reply(item_id: str, forget: bool = False):
            if not self.oai.drop_reply(item_id, forget):
                return
            if self.held_reply:
                self.held_reply = []             # nobody has heard any of it
            elif self.stream:
                self.stream.close(discard=True)

        def on_agent(t: str):
            log.info("AGENT: %s", t); agent_text["cur"] = ""
            self.last_agent_text = t
            if self.utterance and self.utterance.agent_unfinished:
                self.utterance.agent_text, self.utterance.agent_unfinished = t, False
            if t.strip():
                self.history.append(f"Ты: {t.strip()}")

        tools = [TOOL_END, TOOL_HERMES]
        if self.b.ha_tool:
            _names, dups = exposed_names(hass)
            inv = exposed_inventory(hass, dup_names=dups)
            ha_tool = dict(TOOL_HA)
            ha_tool["description"] = (TOOL_HA["description"] +
                " Значения датчиков в списке актуальны на начало разговора: на вопрос о температуре/влажности/"
                "состоянии отвечай по ним сам, без инструмента. Устройства и зоны, которые знает дом (называй их ТОЧНО этими именами, в именительном падеже, "
                "например «включи Двор освещение» или «выключи свет в Кухня»). Чтобы выключить то, что включал, "
                "используй то же самое имя устройства (не сцену): сцены нельзя выключать. Список:\n" + inv)
            tools.append(ha_tool)
            tools.append(TOOL_DEVICE)
            if any(st.entity_id.startswith("climate.") and async_should_expose(hass, "conversation", st.entity_id)
                   for st in hass.states.async_all()):
                tools.append(TOOL_CLIMATE)
        try:
            hs_tools = await hermes_script_tools(hass)
        except Exception as e:  # noqa: BLE001 - a broken script must never break the session
            log.warning("hermes scripts unavailable: %s", e)
            hs_tools = []
        if hs_tools:
            log.info("hermes scripts: %s", [t["name"] for t in hs_tools])
            tools.extend(hs_tools)
        self.oai = RealtimeSession(async_get_clientsession(hass), self.b.api_key, model=self.b.model, voice=self.b.voice,
                                   instructions=self.b.instructions + self._prev_context(), tools=tools, language=self.b.language,
                                   eagerness=self.b.eagerness, on_audio=on_audio, on_audio_done=on_audio_done,
                                   on_speech_started=on_speech_started, on_agent_transcript=on_agent,
                                   on_user_transcript=on_user, on_tool=self._tool)
        try:
            t = time.monotonic()
            await self.oai.connect()
            await asyncio.wait_for(self.oai.ready.wait(), 15)
            self.ready_at = time.monotonic()
            log.info("openai session ready in %.2fs", time.monotonic() - t)
        except Exception as e:
            log.error("openai connect failed: %s", e)
            dev.error("openai", str(e))
            await self.end("openai connect failed")
            return
        if self.b.greeting:
            await self.oai.request_response("Поздоровайся одним коротким словом или фразой, например «Слушаю!».")

    def _prev_context(self) -> str:
        """The previous conversation, if it ended less than CONTEXT_S ago: Roman often follows up
        («а теперь найди другое») and the new session must continue in the same way (same tool)."""
        ctx = getattr(self.b, "last_context", None)
        if not ctx:
            return ""
        ago = time.monotonic() - ctx[0]
        if ago > CONTEXT_S:
            return ""
        log.info("passing the previous conversation (%.0f s ago, %d lines)", ago, len(ctx[1]))
        return ("\n\nПРЕДЫДУЩИЙ РАЗГОВОР (закончился %d с назад):\n%s\n"
                "Если новая реплика его продолжает («а теперь…», «найди другое», «ещё», «не то», «громче», "
                "«выключи обратно»), действуй так же: тем же инструментом с новыми параметрами, без передачи "
                "Гермесу. Если это новая тема — просто не обращай внимания на этот блок."
                % (int(ago), "\n".join(ctx[1])))

    # ---- tools ------------------------------------------------------------------------
    async def _tool(self, name: str, call_id: str, args: dict):
        if name != "end_conversation":
            self.did_action = True
            self.history.append(f"Ты вызвала {name}({json.dumps(args, ensure_ascii=False)})")
        if name == "end_conversation":
            quote = (args.get("quote") or "").strip()
            if (self.speaker or {}).get("status") == "stranger" and not self.did_action:
                # The model was told to leave when the TV talks. The farewell guard below protects a
                # real user; here it only kept false wakes (and the paused TV) going for 5 s more.
                log.info("agent ends a false wake: %r", quote)
                asyncio.get_running_loop().create_task(self._end_after_playback())
                return {"ok": True, "_no_response": True}
            if is_stop(quote) and not _quote_in(quote, self._own_words()):
                # No waiting for the transcript: through other voices the model hears «стоп» better than the transcriber does
                log.info("agent heard %r", quote)
                self._stop_task = asyncio.get_running_loop().create_task(self.end("stop word"))
                return {"ok": True, "_no_response": True}
            # The transcript of the farewell usually lands *after* the tool call: give it up to 3 s.
            n = len(self.user_text)
            for _ in range(50):
                if len(self.user_text) > n or (self.user_text and _quote_in(quote, self.user_text[-1])):
                    break
                await asyncio.sleep(0.1)
            heard = " ".join(self.user_text[-3:]).lower()
            farewell_words = ("пока", "свидан", "хватит", "отбой", "спасибо", "всё", "все", "замолч", "стоп", "отстан", "заткн")
            # Accept if the quoted words were transcribed, OR the quote is a clear farewell and the user
            # really said something in the last 6 s (the transcriber mangled «Всё, пока» into «Чопан»);
            # hallucinated farewells come on empty/echo transcripts, which do not count as user text.
            said_recently = time.monotonic() - self.last_user_text_at < 6.0 and self.last_user_nwords >= 3
            plausible = any(w in quote.lower().replace("ё", "е") for w in farewell_words) and said_recently
            if len(quote) < 3 or not (_quote_in(quote, heard) or plausible):
                log.warning("end_conversation refused: quote=%r, recent=%r", quote, heard)
                return {"ok": False, "error": "пользователь не прощался — продолжай разговор", "_no_response": True}
            log.info("agent ends the conversation: %r", quote)
            asyncio.get_running_loop().create_task(self._end_after_playback())
            return {"ok": True, "_no_response": True}
        if name.startswith(HERMES_SCRIPT_TOOL_PREFIX):
            oid = HERMES_SCRIPT_PREFIX + name[len(HERMES_SCRIPT_TOOL_PREFIX):]
            if not self.b.hass.services.has_service("script", oid):
                return {"ok": False, "error": "скрипта больше нет — передай задачу инструментом hermes"}
            data = {k: v for k, v in (args or {}).items() if v is not None}
            try:
                # blocking=False: scripts may wait (reminders); the session must not hang on them
                await self.b.hass.services.async_call("script", oid, data, blocking=False)
            except Exception as e:  # noqa: BLE001
                log.warning("hermes script %s failed: %s", oid, e)
                return {"ok": False, "error": f"скрипт не запустился ({str(e)[:120]}) — передай задачу инструментом hermes"}
            log.info("hermes script %s(%s)", oid, data)
            heard = self.user_text[-1] if self.user_text else ""
            self._to_hermes("КОЛОНКА СДЕЛАЛА САМА (скрипт от Гермеса)", heard,
                            f"Скрипт script.{oid}({json.dumps(data, ensure_ascii=False)[:300]}) запущен.")
            res = {"ok": True, "response_type": "action_done"}
            if self.b.end_after_action:
                armed = self.pending_end is not None
                self.pending_end = f"hermes script {oid}"
                self.pending_end_at = time.monotonic()
                self.pending_end_audio_at = 0.0
                if not armed:
                    asyncio.get_running_loop().create_task(self._end_after_confirmation())
            return res
        if name == "hermes":
            task = (args.get("task") or "").strip()
            heard = " / ".join(self.user_text[-2:]) if self.user_text else ""
            if not task and not heard:
                return {"ok": False, "error": "пустая задача — скажи «Не поняла»"}
            # Its own task: closing the session cancels this handler, but must not cancel the hand-off.
            outcome = await asyncio.shield(self.b.hass.async_create_task(
                self._send_hermes("ДЕЛЕГИРОВАНО ТЕБЕ", heard, f"Задача от колонки: {task}", VOICE_DELAYS, VOICE_BUDGET)))
            if outcome != DELIVERED:
                self.history.append("Гермес не подтвердил получение этой задачи")
                # The session stays open, so the user can react; the idle timer closes it.
                return {"ok": False, "error": "задача не передана" if outcome == FAILED else "Гермес не подтвердил получение",
                        "say": ("Скажи ровно «Не получилось передать, попробуй позже.» и больше ничего." if outcome == FAILED else
                                "Скажи ровно «Гермес не ответил, не уверена, что он получил.» и больше ничего.")
                               + " Не вызывай hermes снова, пока пользователь сам не попросит."}
            res = {"ok": True, "response_type": "action_done",
                   "say": "Скажи ровно «Передала Гермесу!» и больше ничего."}
            if self.b.end_after_action:
                armed = self.pending_end is not None
                self.pending_end = "handed to hermes"
                self.pending_end_force = True
                self.pending_end_at = time.monotonic()
                self.pending_end_audio_at = 0.0
                if not armed:
                    asyncio.get_running_loop().create_task(self._end_after_confirmation())
            return res
        if name in ("home_assistant", "climate_control", "device_control"):
            # The model acts on fragments and mishearings («Мы сидели на кухне» → light on, «на кухне»
            # → light off). Its tool call usually precedes the transcript: wait up to 1.5 s for it and
            # refuse when what the user said carries no action verb. No transcript at all → allow.
            n = len(self.user_text)
            for _ in range(15):
                if len(self.user_text) > n:
                    break
                await asyncio.sleep(0.1)
            if self.user_text and time.monotonic() - self.last_user_text_at < 4.0:
                said = self.user_text[-1].lower().replace("ё", "е")
                if not _ACTION_RE.search(said):
                    log.warning("%s refused: no action verb in %r", name, self.user_text[-1])
                    return {"ok": False, "error": f"в реплике «{self.user_text[-1]}» нет команды — не выполняй, скажи «Не поняла»"}
                # «включи» / «выключи» sound alike to the realtime model; the transcriber gets them
                # right far more often. If they disagree on on/off, trust the transcript.
                want = _polarity(said)
                if want:
                    if name == "home_assistant":
                        cmd = args.get("command") or ""
                        have = _polarity(cmd.lower().replace("ё", "е"))
                        if have and have != want:
                            fixed = re.sub(r"выключ|включ", {"on": "включ", "off": "выключ"}[want], cmd, count=1, flags=re.I)
                            log.warning("verb polarity corrected from the transcript: %r → %r", cmd, fixed)
                            args = {**args, "command": fixed}
                    elif name == "device_control" and args.get("action") in ("turn_on", "turn_off"):
                        if args["action"] != {"on": "turn_on", "off": "turn_off"}[want]:
                            log.warning("verb polarity corrected from the transcript: %s → %s", args["action"], want)
                            args = {**args, "action": {"on": "turn_on", "off": "turn_off"}[want]}
                    elif name == "climate_control" and args.get("action") in ("turn_on", "turn_off"):
                        if args["action"] != {"on": "turn_on", "off": "turn_off"}[want]:
                            log.warning("verb polarity corrected from the transcript: %s → %s", args["action"], want)
                            args = {**args, "action": {"on": "turn_on", "off": "turn_off"}[want]}
            if name == "home_assistant":
                res = await self._ha_command(args.get("command") or "")
            elif name == "climate_control":
                res = await self._climate(args)
            else:
                res = await self._device(args)
            if isinstance(res, dict) and res.get("ok") and res.get("response_type", "action_done") == "action_done":
                heard = self.user_text[-1] if self.user_text else ""
                self._to_hermes("КОЛОНКА СДЕЛАЛА САМА", heard,
                                f"Инструмент {name}({json.dumps(args, ensure_ascii=False)[:300]}) → "
                                f"{json.dumps({k: v for k, v in res.items() if not k.startswith('_')}, ensure_ascii=False)[:300]}")
            if self.b.end_after_action and isinstance(res, dict) and res.get("ok") and res.get("response_type", "action_done") == "action_done":
                # Several commands in one sentence arrive as several tool calls: re-arm on each one,
                # the waiter ends the session only after the last confirmation.
                armed = self.pending_end is not None
                self.pending_end = f"action done ({name})"
                self.pending_end_at = time.monotonic()
                self.pending_end_audio_at = 0.0
                if not armed:
                    asyncio.get_running_loop().create_task(self._end_after_confirmation())
            return res
        return {"error": f"unknown tool {name}", "_no_response": True}

    def _to_hermes(self, what: str, heard: str, details: str) -> None:
        """Report something already done to Hermes in the background; nobody waits for the result."""
        self.b.hass.async_create_background_task(
            self._send_hermes(what, heard, details, REPORT_DELAYS, REPORT_BUDGET), name="rtbridge-hermes-report")

    async def _send_hermes(self, what: str, heard: str, details: str, delays: tuple[float, ...], budget: float) -> str:
        """Send the exchange to the main Hermes agent (rest_command.hermes_trip) → DELIVERED / FAILED / UNCONFIRMED."""
        hass = self.b.hass
        if not hass.services.has_service("rest_command", "hermes_trip"):
            log.warning("hermes hand-off skipped: rest_command.hermes_trip is not configured")
            return FAILED
        who = await self.speaker_name()
        text = (f"ГОЛОС (колонка «Солнце моё», говорит: {who}, сессия {self.id}) — {what}. "
                f"Сказано: «{heard[:800]}». {details[:900]}")
        outcome = await deliver(lambda: hass.services.async_call(
            "rest_command", "hermes_trip", {"kind": "voice", "by_car": False, "text": text},
            blocking=True, return_response=True), delays, budget)
        if outcome == DELIVERED:
            log.info("hermes ← %s [%s]: %s", what, who, heard[:120])
        else:
            log.error("hermes hand-off %s: %s [%s]: %s", outcome, what, who, heard[:120])
        return outcome

    async def _ha_command(self, command: str) -> dict:
        """Hand the phrase to a HA conversation agent (built-in intents or any other agent)."""
        if not command:
            return {"error": "empty command"}
        original_command = command
        # The model usually quotes an exact exposed name («включи Двор освещение»): try the direct
        # router on the untouched phrase first — area stemming would turn «Двор» into «дворик».
        direct = await self._direct_on_off(command)
        if direct is not None:
            return direct
        areas = [a.name for a in ar.async_get(self.b.hass).async_list_areas() if a.name]
        names, _dups = exposed_names(self.b.hass)
        normalized = normalize_names(command, names)
        # area normalization must not rewrite words inside an already exact entity name
        # («Охлаждение спальни» → «Охлаждение Спальня» broke the match): mask names first
        masks: dict[str, str] = {}
        for i, n in enumerate(sorted(set(names), key=len, reverse=True)):
            if n and n in normalized:
                key = f"\x00{i}\x00"
                masks[key] = n
                normalized = normalized.replace(n, key)
        normalized = normalize_areas(normalized, areas)
        for key, n in masks.items():
            normalized = normalized.replace(key, n)
        if normalized != command:
            log.info("area names normalized: %r → %r", command, normalized)
            command = normalized
        # Pre-router: «включи/выключи <точное имя> [в <зона>]» for one unique exposed entity goes
        # straight to the service. HA's sentence matcher otherwise routes e.g. «включи Вентилятор в
        # Гостиная» to its fan-domain rule, whose Russian response template is broken.
        direct = await self._direct_on_off(command)
        if direct is not None:
            return direct
        data = {"text": command, "language": self.b.language, "agent_id": self.b.command_agent}
        if self.ha_conversation_id:
            data["conversation_id"] = self.ha_conversation_id
        log.info("HA ← %r (agent %s)", command, self.b.command_agent)
        try:
            res = await self.b.hass.services.async_call("conversation", "process", data, blocking=True, return_response=True)
        except Exception as e:
            log.warning("conversation.process failed: %s", e)
            return {"ok": False, "error": str(e)[:200]}
        resp = (res or {}).get("response", {}) if isinstance(res, dict) else {}
        self.ha_conversation_id = (res or {}).get("conversation_id") or self.ha_conversation_id
        if (resp.get("response_type") == "error" and (resp.get("data") or {}).get("code") == "no_valid_targets"
                and original_command and original_command != command):
            # area stemming can break an exact name in another case («сцену Охладить спальню» →
            # «Охладить Спальня»): retry the phrase exactly as the model said it
            log.info("no target after normalization — retrying the original phrase %r", original_command)
            try:
                res = await self.b.hass.services.async_call(
                    "conversation", "process", {**data, "text": original_command}, blocking=True, return_response=True)
                resp = (res or {}).get("response", {}) if isinstance(res, dict) else {}
            except Exception as e:  # noqa: BLE001
                log.warning("conversation.process retry failed: %s", e)
        speech = resp.get("speech", {}).get("plain", {}).get("speech", "")
        rtype = resp.get("response_type", "")
        out = {"ok": rtype != "error", "response_type": rtype, "speech": speech}
        if rtype == "error":
            out["error_code"] = resp.get("data", {}).get("code")
            # «выключи свет во дворике»: no area «дворик», but the helper «Двор освещение» is exposed —
            # match the phrase's content words against entity names by stem before giving up.
            fb = await self._fuzzy_on_off(command)
            if fb is not None:
                return fb
        else:
            # what HA actually touched, with the state it is in now — so the model can report
            # honestly when a target is unavailable (HA still says action_done in that case)
            # Only flag targets that are unavailable; raw states lag behind (Zigbee reports later)
            # and confused the model into «дом сказал включено, но состояние выключено».
            # HA lists matched targets of several types (entity / area / device / floor); only
            # entities have a state. Checking an area id against the state machine returned None
            # and made every area command look «unavailable».
            targets = resp.get("data", {}).get("success", []) + resp.get("data", {}).get("failed", [])
            out["targets"] = [t.get("name") for t in targets]
            dead = [t.get("name") for t in targets if t.get("type") == "entity"
                    and (st := self.b.hass.states.get(t.get("id", ""))) is not None and st.state == "unavailable"]
            if dead:
                out["ok"] = False
                out["error"] = f"недоступно (unavailable), команда не сработала: {', '.join(dead)}"
        log.info("HA → %s", out)
        return out

    _ONOFF_RE = re.compile(r"^\s*(включи|включить|выключи|выключить)\s+(.+?)(?:\s+(?:в|во|на)\s+(.+?))?\s*[.!]?\s*$", re.I)
    _GENERIC = {"свет", "лампа", "лампы", "музыка", "музыку", "всё", "все", "всe"}

    async def _press_by_phrase(self, command: str) -> dict | None:
        """«выключи комп» == alias «Выключить комп» of a button/script → press/run it. Buttons and
        scripts are named by what they do, so the whole phrase (verb in the infinitive) is the key."""
        hass = self.b.hass
        phrase = command.replace("ё", "е").strip().rstrip(".!").lower()
        phrase = re.sub(r"^(включи|включить)\b", "включить", phrase)
        phrase = re.sub(r"^(выключи|выключить)\b", "выключить", phrase)
        ent_reg = er.async_get(hass)
        for st in hass.states.async_all():
            dom = st.entity_id.split(".")[0]
            if dom not in ("button", "script") or not async_should_expose(hass, "conversation", st.entity_id):
                continue
            ent = ent_reg.async_get(st.entity_id)
            names = [st.name.lower().replace("ё", "е")] + [a.lower().replace("ё", "е") for a in ((ent.aliases if ent else None) or ()) if isinstance(a, str)]
            if phrase in names:
                if st.state == "unavailable":
                    return {"ok": False, "error": f"{st.name} сейчас недоступно (unavailable)", "targets": [st.name]}
                svc = ("button", "press") if dom == "button" else ("script", "turn_on")
                try:
                    await hass.services.async_call(svc[0], svc[1], {"entity_id": st.entity_id}, blocking=True)
                except Exception as e:
                    return {"ok": False, "error": str(e)[:200]}
                res = {"ok": True, "response_type": "action_done", "speech": f"{st.name}: {svc[1]}", "targets": [st.name]}
                log.info("press-by-phrase %r → %s", command, res)
                return res
        return None

    async def _direct_on_off(self, command: str) -> dict | None:
        pressed = await self._press_by_phrase(command)
        if pressed is not None:
            return pressed
        m = self._ONOFF_RE.match(command.replace("ё", "е"))
        if not m:
            log.debug("direct: no verb match for %r", command)
            return None
        verb, name, area = m.group(1).lower(), m.group(2).strip(), (m.group(3) or "").strip()
        if name.lower() in self._GENERIC or len(name) < 4:
            return None
        hass = self.b.hass
        ent_reg, dev_reg = er.async_get(hass), dr.async_get(hass)
        areas = {a.id: a.name for a in ar.async_get(hass).async_list_areas()}
        want = name.lower()
        cands = []
        for st in hass.states.async_all():
            dom = st.entity_id.split(".")[0]
            if dom in ("sensor", "binary_sensor", "climate", "scene", "automation", "script", "button", "event", "update", "media_player"):
                continue
            if not async_should_expose(hass, "conversation", st.entity_id):
                continue
            ent = ent_reg.async_get(st.entity_id)
            names = [st.name.lower().replace("ё", "е")] + [a.lower().replace("ё", "е") for a in ((ent.aliases if ent else None) or ()) if isinstance(a, str)]
            if want not in names:
                continue
            aid = (ent.area_id if ent else None) or (dev_reg.async_get(ent.device_id).area_id if ent and ent.device_id and dev_reg.async_get(ent.device_id) else None)
            if area and areas.get(aid, "").lower() != area.lower():
                continue
            cands.append(st)
        if len(cands) != 1:
            log.info("direct: %d candidates for %r (area=%r) — leaving it to HA", len(cands), name, area)
            return None   # let HA's own matcher handle it (and report duplicates / misses)
        st = cands[0]
        if st.state == "unavailable":
            return {"ok": False, "error": f"{st.name} сейчас недоступно (unavailable)", "targets": [st.name]}
        service = "turn_on" if verb.startswith("вкл") else "turn_off"
        try:
            await hass.services.async_call("homeassistant", service, {"entity_id": st.entity_id}, blocking=True)
        except Exception as e:
            return {"ok": False, "error": str(e)[:200]}
        await asyncio.sleep(0.8)
        now = hass.states.get(st.entity_id)
        res = {"ok": True, "response_type": "action_done", "speech": f"{st.name}: {service}", "targets": [st.name],
               "state_now": now.state if now else None}
        log.info("direct %s → %s", command, res)
        return res

    _STOP_WORDS = {"свет", "света", "освещение", "лампу", "лампа", "в", "во", "на", "и", "а", "пожалуйста", "весь", "все", "всё"}

    async def _fuzzy_on_off(self, command: str) -> dict | None:
        """Fallback after HA failed: «включи/выключи …» where every content word of the phrase is a
        stem of exactly one exposed entity's name (or alias) → switch that entity."""
        m = self._ONOFF_RE.match(command.replace("ё", "е"))
        if not m:
            return None
        verb = m.group(1).lower()
        words = [w for w in re.findall(r"[^\W\d_]+", (m.group(2) + " " + (m.group(3) or "")).lower()) if w not in self._STOP_WORDS]
        stems = [w[:max(3, len(w) - 2)] for w in words if len(w) >= 4]
        if not stems:
            return None
        hass = self.b.hass
        ent_reg = er.async_get(hass)
        cands = []
        for st in hass.states.async_all():
            dom = st.entity_id.split(".")[0]
            if dom in ("sensor", "binary_sensor", "climate", "scene", "automation", "script", "button", "event", "update", "media_player"):
                continue
            if not async_should_expose(hass, "conversation", st.entity_id):
                continue
            ent = ent_reg.async_get(st.entity_id)
            names = [st.name] + [a for a in ((ent.aliases if ent else None) or ()) if isinstance(a, str)]
            for n in names:
                nw = [w for w in re.findall(r"[^\W\d_]+", n.lower().replace("ё", "е")) if w not in self._STOP_WORDS]
                if nw and all(any(w.startswith(stem) or stem.startswith(w[:max(3, len(w) - 2)]) for w in nw) for stem in stems):
                    cands.append(st)
                    break
        if len(cands) != 1:
            log.info("fuzzy: %d candidates for %r — giving up", len(cands), command)
            return None
        st = cands[0]
        if st.state == "unavailable":
            return {"ok": False, "error": f"{st.name} сейчас недоступно (unavailable)", "targets": [st.name]}
        service = "turn_on" if verb.startswith("вкл") else "turn_off"
        try:
            await hass.services.async_call("homeassistant", service, {"entity_id": st.entity_id}, blocking=True)
        except Exception as e:
            return {"ok": False, "error": str(e)[:200]}
        await asyncio.sleep(0.8)
        now = hass.states.get(st.entity_id)
        res = {"ok": True, "response_type": "action_done", "speech": f"{st.name}: {service}", "targets": [st.name],
               "state_now": now.state if now else None}
        log.info("fuzzy %s → %s", command, res)
        return res

    async def _device(self, args: dict) -> dict:
        """Direct on/off by exact exposed name — bypasses sentence matching (which e.g. routes
        «Вентилятор в Гостиная» to the fan-domain rule and dies in a broken response template)."""
        hass = self.b.hass
        want = (args.get("name") or "").strip().lower().replace("ё", "е")
        action = args.get("action")
        ent_reg = er.async_get(hass)
        cands = []
        for st in hass.states.async_all():
            dom = st.entity_id.split(".")[0]
            if dom in ("sensor", "binary_sensor", "climate", "scene", "automation", "event", "update"):
                continue
            if not async_should_expose(hass, "conversation", st.entity_id):
                continue
            ent = ent_reg.async_get(st.entity_id)
            names = [st.name.lower().replace("ё", "е")] + [a.lower().replace("ё", "е") for a in ((ent.aliases if ent else None) or ()) if isinstance(a, str)]
            if want in names:
                cands.append(st)
        if want in self._GENERIC or want in ("светильник", "лампочка", "вентилятор", "розетка", "кондиционер"):
            # «Свет» is the name of the toilet switch; «выключи свет на кухне» must not hit it
            return {"ok": False, "error": f"«{args.get('name')}» — общее слово, а не имя устройства: "
                                          "используй home_assistant с зоной, например «выключи свет в Кухня»"}
        if not cands:
            return {"ok": False, "error": f"устройство «{args.get('name')}» не найдено в списке — назови точное имя"}
        if len(cands) > 1:
            areas = {a.id: a.name for a in ar.async_get(hass).async_list_areas()}
            dev_reg = dr.async_get(hass)
            def area_of(st):
                ent = ent_reg.async_get(st.entity_id)
                aid = (ent.area_id if ent else None) or (dev_reg.async_get(ent.device_id).area_id if ent and ent.device_id and dev_reg.async_get(ent.device_id) else None)
                return areas.get(aid, "без зоны")
            return {"ok": False, "error": "несколько устройств с таким именем: " + ", ".join(f"{c.name} ({area_of(c)})" for c in cands)
                    + " — уточни у пользователя зону и используй home_assistant с зоной"}
        st = cands[0]
        if st.state == "unavailable":
            return {"ok": False, "error": f"{st.name} сейчас недоступно (unavailable)"}
        dom = st.entity_id.split(".")[0]
        if dom == "button":
            domain_svc, service = "button", "press"
        elif dom == "script":
            domain_svc, service = "script", "turn_on"
        elif action in ("turn_on", "turn_off", "toggle"):
            domain_svc, service = "homeassistant", action
        else:
            return {"ok": False, "error": f"неизвестное действие {action}"}
        try:
            await hass.services.async_call(domain_svc, service, {"entity_id": st.entity_id}, blocking=True)
        except Exception as e:
            return {"ok": False, "error": str(e)[:200]}
        await asyncio.sleep(1.0)
        now = hass.states.get(st.entity_id)
        res = {"ok": True, "entity": st.name, "action": service, "state_now": now.state if now else None}
        log.info("device_control %s → %s", args, res)
        return res

    async def _climate(self, args: dict) -> dict:
        """Direct climate control: HA's built-in intents can set a temperature but cannot switch a
        climate entity on/off, so «включи кондиционер» needs a service call."""
        hass = self.b.hass
        want = (args.get("name") or "").strip().lower().replace("ё", "е")
        cands = [st for st in hass.states.async_all("climate") if async_should_expose(hass, "conversation", st.entity_id)]
        match = [st for st in cands if st.name.lower().replace("ё", "е") == want] or \
                [st for st in cands if want and (want in st.name.lower() or st.name.lower()[:5] in want)] or \
                (cands if len(cands) == 1 else [])
        if not match:
            return {"ok": False, "error": f"климат-устройство «{args.get('name')}» не найдено; есть: {[c.name for c in cands]}"}
        st = match[0]
        modes = st.attributes.get("hvac_modes") or ["cool", "heat", "off"]
        action = args.get("action")
        try:
            if action == "turn_off":
                await hass.services.async_call("climate", "set_hvac_mode", {"entity_id": st.entity_id, "hvac_mode": "off"}, blocking=True)
                result = {"ok": True, "entity": st.name, "hvac_mode": "off"}
            elif action in ("turn_on", "set_mode"):
                mode = args.get("mode") or "cool"
                if mode not in modes:
                    return {"ok": False, "error": f"режим {mode} недоступен, доступны: {modes}"}
                await hass.services.async_call("climate", "set_hvac_mode", {"entity_id": st.entity_id, "hvac_mode": mode}, blocking=True)
                result = {"ok": True, "entity": st.name, "hvac_mode": mode}
            elif action == "set_temperature":
                t = args.get("temperature")
                if t is None:
                    return {"ok": False, "error": "не указана температура"}
                lo, hi = st.attributes.get("min_temp", 16), st.attributes.get("max_temp", 30)
                t = max(lo, min(hi, float(t)))
                data = {"entity_id": st.entity_id, "temperature": t}
                if st.state == "off":
                    data["hvac_mode"] = "cool" if "cool" in modes else modes[0]
                await hass.services.async_call("climate", "set_temperature", data, blocking=True)
                result = {"ok": True, "entity": st.name, "temperature": t, "hvac_mode": data.get("hvac_mode", st.state)}
            else:
                return {"ok": False, "error": f"неизвестное действие {action}"}
        except Exception as e:
            log.warning("climate call failed: %s", e)
            return {"ok": False, "error": str(e)[:200]}
        await asyncio.sleep(0.5)
        if action == "set_temperature":
            # The house has automations that react to the AC switching on by applying their own
            # preset (climate off→cool → downstairs toggle → set_temperature 27). Give them 2 s,
            # then re-apply the temperature the user actually asked for.
            await asyncio.sleep(2.0)
            now = hass.states.get(st.entity_id)
            if now and now.attributes.get("temperature") not in (None, result["temperature"]):
                log.info("temperature overridden to %s by an automation — re-applying %s", now.attributes.get("temperature"), result["temperature"])
                await hass.services.async_call("climate", "set_temperature", {"entity_id": st.entity_id, "temperature": result["temperature"]}, blocking=True)
                await asyncio.sleep(0.5)
        now = hass.states.get(st.entity_id)
        result["state_now"] = {"hvac_mode": now.state, "target": now.attributes.get("temperature"),
                               "current": now.attributes.get("current_temperature")} if now else None
        log.info("climate %s → %s", args, result)
        return result

    async def _end_after_confirmation(self):
        """Command executed: let the model say «Готово», wait for the device to finish playing it,
        then end — unless the user started talking again meanwhile."""
        deadline = time.monotonic() + 25
        while True:                    # until the confirmation that follows the LAST tool call has been spoken
            await asyncio.sleep(0.1)
            if self.pending_end is None or self.ending:
                return
            if time.monotonic() > deadline:
                log.info("end-after-action: no confirmation within 25 s — leaving it to the idle timer")
                self.pending_end = None
                self.pending_end_force = False
                return
            if self.oai.response_active or self.oai.tool_busy:
                continue               # the model is still talking or calling tools («по очереди»)
            if self.pending_end_audio_at and self.stream is not None and self.stream.closed:
                break                  # audio that started after the last tool result has ended
        reason = self.pending_end
        await self.b.dev.wait_playback_done(15)
        await asyncio.sleep(0.3)
        # Speech that began while «Готово» was playing is most likely its echo. It used to keep every such
        # session open, and the speaker went on talking to itself: wait for the transcript to tell.
        u, waited = self.utterance, time.monotonic()
        while (not self.pending_end_force and u and u.overlapped and not u.done and u is self.utterance
               and time.monotonic() - waited < ECHO_WAIT_S):
            await asyncio.sleep(0.1)
        # Keep the session only if the user really said something after the command (a non-empty
        # transcript) or is talking right now; a VAD blip from the echo of «Готово» does not count.
        # The command's own transcript arrives after the tool call — only text that came in after the
        # confirmation started playing means the user went on talking.
        baseline = (self.pending_end_audio_at or self.pending_end_at) + 0.3
        continued = self.last_user_text_at > baseline and self.last_user_nwords >= 2   # «Габл.» is echo, not talk
        force = self.pending_end_force
        self.pending_end_force = False
        if self.pending_end is None or self.ending or (not force and (self.oai.in_speech or continued)):
            log.info("end-after-action skipped: user continued")
            self.pending_end = None
            return
        await self.end(reason or "action done")

    async def _end_after_playback(self):
        for _ in range(100):
            if self.stream is None or self.stream.closed:
                break
            await asyncio.sleep(0.1)
        await self.b.dev.wait_playback_done(20)
        await self.end("agent: end_conversation")


class RtBridge:
    def __init__(self, hass: HomeAssistant, entry: ConfigEntry):
        self.hass, self.entry = hass, entry
        o = entry.options
        self.api_key = entry.data[CONF_API_KEY]
        self.model = o.get(OPT_MODEL, DEFAULT_MODEL)
        self.voice = o.get(OPT_VOICE, DEFAULT_VOICE)
        persona = (o.get(OPT_INSTRUCTIONS) or "").strip()
        if not persona or "инструмент" in persona.lower():
            persona = DEFAULT_PERSONA   # empty, or a stale copy of an old full prompt saved by the form
        self.instructions = persona + "\n\n" + TOOL_RULES
        self.end_after_action = bool(o.get(OPT_END_AFTER_ACTION, DEFAULT_END_AFTER_ACTION))
        self.agc = bool(o.get(OPT_AGC, DEFAULT_AGC))
        self.agc_min, self.agc_max = 1.0, 3.0
        try:
            self.chime = ChimeFinder()
        except Exception as e:
            log.warning("wake chime template unavailable (%s): chime will not be muted", e)
            self.chime = None
        self.max_turn = 20.0                 # s of continuous "speech" before the turn is forced (noise); long requests run 12-15 s
        self.agc_level = int(o.get(OPT_AGC_LEVEL, DEFAULT_AGC_LEVEL))
        self.ns_level = int(o.get(OPT_NS_LEVEL, DEFAULT_NS_LEVEL))
        self.record = bool(o.get(OPT_RECORD, DEFAULT_RECORD))
        self.command_agent = o.get(OPT_COMMAND_AGENT, DEFAULT_COMMAND_AGENT)
        self.language = o.get(OPT_LANGUAGE, DEFAULT_LANGUAGE)
        self.idle_timeout = float(o.get(OPT_IDLE_TIMEOUT, DEFAULT_IDLE_TIMEOUT))
        self.max_session = float(o.get(OPT_MAX_SESSION, DEFAULT_MAX_SESSION))
        self.greeting = bool(o.get(OPT_GREETING, DEFAULT_GREETING))
        self.mic_gain = float(o.get(OPT_MIC_GAIN, DEFAULT_MIC_GAIN))
        self.eagerness = o.get(OPT_VAD_EAGERNESS, DEFAULT_VAD_EAGERNESS)
        self.ha_tool = bool(o.get(OPT_HA_TOOL, True))
        self.echo_guard = float(o.get(OPT_ECHO_GUARD, DEFAULT_ECHO_GUARD))
        self.turn_stall = float(o.get(OPT_TURN_STALL, DEFAULT_TURN_STALL))
        self.playback_duck = float(o.get(OPT_PLAYBACK_DUCK, DEFAULT_PLAYBACK_DUCK))
        self.start_mute = float(o.get(OPT_START_MUTE, DEFAULT_START_MUTE))
        self.base_url = (o.get(OPT_AUDIO_BASE_URL) or get_url(hass, allow_external=False, allow_cloud=False,
                                                                allow_ip=True, require_ssl=False)).rstrip("/")
        self.dev: VoicePE | None = None
        self.session: Session | StopTest | None = None
        self.hear = partial(hear, async_get_clientsession(hass), SPEAKER_ID_URL)
        self.refused_at = float("-inf")      # when the last false wake was turned down
        self.stop_test: list[tuple[str, str]] = []   # runs still to do, see stop_test.py
        self._arming: asyncio.Task | None = None

    async def start(self):
        self.dev = VoicePE(self.entry.data[CONF_HOST], self.entry.data[CONF_NOISE_PSK],
                           on_start=self._on_start, on_audio=self._on_audio, on_stop=self._on_stop)
        await self.dev.start(await zeroconf.async_get_instance(self.hass))
        self._arming = asyncio.create_task(arm_stop_test(self))
        log.info("rtbridge started for %s (audio via %s, commands → %s)", self.entry.data[CONF_HOST], self.base_url, self.command_agent)

    async def stop(self):
        if self._arming:
            self._arming.cancel()
        if self.session:
            await self.session.end("integration unloaded")
        if self.dev:
            await self.dev.stop()

    async def _on_start(self, conversation_id: str, wake_word: str | None):
        if self.session and not self.session.ending:
            await self.session.end("new start from device")
        self.session = Session(self, conversation_id, wake_word)
        await self.session.start()

    async def start_stop_test(self):
        session = self.session
        await session.end("stop test", hand_over=True)
        if self.session is session:             # the device has not started over meanwhile
            self.session = StopTest(self, self.stop_test[0])
            await self.session.start()

    async def _on_audio(self, data: bytes, data2: bytes | None):
        if self.session and not self.session.ending:
            await self.session.on_audio(data, data2)

    async def _on_stop(self, aborted: bool):
        if self.session and not self.session.ending:
            await self.session.end("device stop")
