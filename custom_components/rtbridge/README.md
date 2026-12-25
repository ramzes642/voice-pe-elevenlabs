# rtbridge — Home Assistant custom integration

The same bridge as `../../rtbridge/`, running **inside Home Assistant**, configured from the UI,
and with Home Assistant itself as a tool the voice agent can call.

```
«солнце моё» → Voice PE streams mic (native API) → rtbridge (in HA) ⇄ OpenAI Realtime
                                                      │ response audio: HA HTTP view /api/rtbridge/stream/<id>.wav → device media player
                                                      └ tool home_assistant("включи свет на кухне") → conversation.process (agent of your choice)
```

## Install

1. `make ha-deploy` copies `custom_components/rtbridge/` into HA's config dir on the Pi and
   import-checks it inside the container. Restart Home Assistant.
2. Settings → Devices & services → Add integration → **Realtime Voice Bridge (OpenAI)**.
   Pick the Voice PE from the list of ESPHome devices (host + encryption key come from its
   ESPHome entry, nothing to type) and paste the OpenAI API key.
3. Stop the standalone service if it is running: `make bridge-stop` (and `sudo systemctl disable rtbridge`).
   Both subscribe as `rtbridge*`; the last one to subscribe wins, so run only one.

Needs firmware with the patched `voice_assistant` + `api` + WAV codec (`make flash`, fw ≥ v18).

## Options (⚙ Configure)

| Option | Default | Notes |
|---|---|---|
| Realtime model / Voice | `gpt-realtime-2.1` / `marin` | |
| Agent instructions | Russian persona + tool rules | tells the model to route smart-home requests to `home_assistant` |
| Let the agent control Home Assistant | on | adds the `home_assistant(command)` tool |
| Conversation agent that executes commands | `conversation.home_assistant` | the built-in agent handles «включи свет…», timers, scenes, states over **exposed entities** (Settings → Voice assistants → Expose). Pick `conversation.hermes_assist` to route commands to hermes instead |
| Language | `ru` | passed to the agent and to transcription |
| Greet on wake | on | «Слушаю!» right after the wake word |
| Turn detection eagerness | auto | semantic VAD; `high` answers faster, `low` lets you pause |
| End session after silence / max length | 25 s / 600 s | |
| Microphone gain | 16 | the AEC channel without AGC is quiet (used only while the device plays) |
| AGC | on | gentle (≤x3) on the XMOS ASR channel; never lifts the noise floor above −22 dBFS |

Updating: `make ha-deploy`, then `make ha-reload` — the bridge re-imports its code within ~5 s, HA keeps
running. A full HA restart is needed only for `__init__.py`, `config_flow.py`, `manifest.json` or the HTTP
view. Code that does not import is ignored (the previous version keeps running, see the HA log).

`make stop-test` arms a test of hearing «стоп» over the speaker's own voice: after it, «солнце моё» + «проверка» makes the
speaker read for a minute while you say «стоп» after every number; both mic channels are recorded, each with its own
stage of the XMOS processing, into `<config>/stop_test/`. Details in `stop_test.py`.

**Was it «солнце моё»?** The wake word model also fires on films and on people talking to each other. The device sends what fired it,
and the recogniser on the Pi (`speaker_id/`, `ears.py`) reads it before anything else happens: 0.6 s after the wake the bridge either
fires `rtbridge_session` `listening` (the automations pause the TV on it) or ends the session as a `false wake`; until then nothing goes
to OpenAI. The same wake word again within 10 s after a refusal is taken as real. HA's log shows the verdict:
`wake word: 'сколько это стоит', 22.0 from «солнце моё»` (the limit is `WAKE_COST` = 15).

**«Стоп»** is listened for in three places: by the device while it speaks itself, by the recogniser on the Pi all through the
conversation, whoever else is talking (`transcript.stop_in`), and in OpenAI's transcript. «Стоп», «отстань», «замолчи», «заткнись»,
«отвали» count anywhere in a phrase, «хватит», «прекрати», «перестань», «отбой» only on their own; «стоп музыка» goes to the model.

Without the `speaker-id` container, or with one that has no speech model, every wake counts as real and «стоп» works the other two ways.

Session start: the first 1.3 s of the mic feed are held back; the wake chime is located in them
with a spectral template (`chime.py` + `wake_chime.wav`, must match the chime the firmware plays)
and everything up to its end is zeroed, then the feed is sent. The bridge never sends a media_player STOP (it crashed the
device; the cause and the fix are in `sun-wakeword/firmware/patches/`); closing the paced HTTP stream ends playback within
about a second.

Guards around tool calls: an action tool waits up to 1.5 s for the user's transcript and refuses
if it carries no action verb; on/off polarity follows the transcript when the model heard the
opposite; `device_control` refuses generic names («свет»); `end_conversation` needs a real farewell.

Audio notes: OpenAI's server-side `noise_reduction` is deliberately **off** — its `far_field` filter
garbled clean XMOS audio (turns cut after 1 s, wrong words) and `near_field` heard nothing; the XMOS
already does AEC/NS. The server VAD runs at threshold 0.5; a command is understood down to about
−26 dBFS, so no heavy gain is needed, and heavy gain only turns room noise into «speech».
| Audio base URL | HA internal URL | must be reachable by the device over LAN (http) |

Changing options reloads the entry.

## How commands work

The Realtime model does not get your entity list. It calls `home_assistant(command)` with a
plain Russian phrase; the bridge runs `conversation.process` with the chosen agent and returns
`{response_type, speech}`; the model then speaks the outcome in its own words. With the
built-in agent this is fully local and instant (intents over exposed entities, aliases, areas);
with hermes you get the agentic brain (MCP tools, wolt, …) at the cost of its latency. The
conversation_id is kept for the session so follow-ups («а теперь выключи») work.

Session ends on: «стоп», the model's `end_conversation(quote)` (a farewell must appear in the transcript, a bare «стоп» need not),
the wake word said again, the button, idle timeout, max length.

## Files

`__init__.py` setup/unload · `config_flow.py` UI flows · `bridge.py` sessions + tools ·
`device.py` ESPHome native-API voice-assistant server · `http.py` chunked WAV view ·
`openai_rt.py` Realtime WS on aiohttp · `ears.py` questions to the recogniser on the Pi · `transcript.py` echo, noise and
«стоп» · `wake_clip.py` the audio that fired the wake word · `chime.py` finds the wake chime in the feed · `hermes.py` hand-off · `stop_test.py` recording test for «стоп» · `const.py` defaults
