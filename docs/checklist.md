# Checklist

Keep this updated as work progresses. `[ ]` todo, `[~]` in progress, `[x]` done.

## Phase 0 — Scaffolding
- [x] Create umbrella repo (docs, structure)
- [x] Write README / AGENTS.md / architecture / hardware docs
- [x] `gh auth login` (user, interactive)
- [x] Fork `esphome/home-assistant-voice-pe` → add as submodule `external/`
- [x] Fork `esphome/voice-kit-xmos-firmware` → add as submodule `external/`
- [x] Create **public** GitHub repo + push → https://github.com/ramzes642/voice-pe-elevenlabs

## Phase 1 — Bridge prototype (laptop, NO hardware)  ✅ COMPLETE
De-risked ElevenLabs before touching firmware.
- [x] ElevenLabs Agent "Nyan-cat" (gemini-2.5-flash), **language=ru**, neko persona, voice VD1if7jD…
      — note: dashboard changes require **Publish** to take effect.
- [x] `agent_id` + `ELEVENLABS_API_KEY` in `bridge/.env` (gitignored, verified untracked)
- [x] `bridge/probe.py`: REST config fetch + WS round-trips (text / audio / multi-turn `--tool`)
- [x] **Audio format**: pcm_16000 both input & output
- [x] **Russian**: accurate Scribe STT from audio ("Включи кондиционер во всём доме."),
      Russian TTS + neko persona ("Привет котик! Ня~"). Needs a ~0.6s lead-in so the first word
      isn't clipped, and a settle delay after init.
- [x] **client_tool_call / client_tool_result**: `turn_on_ac` fired, we replied, agent continued.
      Schema: `{tool_name, tool_call_id, parameters:{}, event_id, expects_response}`.
- [x] Feed **real audio** (TTS-generated) → STT validated, not just text
- [x] **Latency**: end-of-input → first agent audio ≈ **0.28 s** 🚀

Protocol confirmed (see docs/architecture.md): WS `wss://api.elevenlabs.io/v1/convai/conversation?agent_id=…`,
auth via `xi-api-key` header; events `conversation_initiation_metadata` (carries audio formats + conversation_id),
`agent_response`, `agent_response_correction`, `audio` (`audio_event.audio_base_64`), `ping`→`pong`,
`client_tool_call`→`client_tool_result`, `user_transcript`, `interruption`; send
`user_message`(text) / `user_audio_chunk`(base64 pcm16k). Turn end = server VAD on trailing silence.

## Hardware test harness (`hwtest/`, laptop ⇄ real Voice PE over air + USB log)
- [x] `ping_pong.py`: laptop says «Солнце моё» + command, records mic, captures ESPHome log over
      USB, local whisper per-second timeline, PASS/FAIL verdict (validated 2026-10-03: wake +1.4s,
      STT +2.8s, answer +4.3s after command on stock fw v14 + hermes bridge)
- [x] `realtime_openai.py`: OpenAI Realtime session (laptop mic/speakers); `dialog.py`: scripted multi-turn
      acoustic test (phrase, wait, phrase, …) with per-second timeline
- [ ] Stage 2 driver: OpenAI Realtime model plays the human (multi-turn, judges answers)
- [x] Root `Makefile`: `make flash` = sync YAML+model → compile on the Pi (ESPHome docker) → OTA → artifacts;
      `make flash-usb` (esptool over the USB cable), `make logs`, `make test`
- [ ] Re-run `ping_pong.py` against el_agent firmware once Phase 3 exists; compare timings

## Realtime dialog on the real device (`rtbridge/`, 2026-10-03)  ✅ WORKING
Goal: «солнце моё» → live full-duplex conversation through the колонка, no HA in the loop.
- [x] Stock-firmware path found: device streams mic over the native API for as long as no
      STT_END/RUN_END arrives; responses play via media_player announcement (HTTP) → full duplex
- [x] Firmware: patched `voice_assistant` (later API subscriber takes over, `rtbridge*` cannot be
      displaced), announcement pipeline `format: NONE` (WAV codec) → fw v17 (`make flash`)
- [x] `rtbridge` service on the Pi (systemd, enabled): aioesphomeapi VA server + chunked-WAV HTTP +
      OpenAI Realtime WS (gpt-realtime-2.1, semantic VAD, no server NR). Mic = ch1 (no AGC, no echo) x16
- [x] Stage 1 loopback (echo of the mic through the device while mic keeps streaming) — verified
- [x] Stage 2 live dialog: answer starts ~1.6–2.1 s after end of question; 14 s answer plays fully
- [x] Barge-in: playback cut ~1.1 s after the user starts talking; new question answered
- [x] `end_conversation` tool (needs the user's quoted farewell, bridge verifies it) → goodbye →
      RUN_END → device idle. Device-side «stop» / wake word also end the session. Idle timeout 25 s
- [x] Device crash on STOP-right-after-start (double free in decoder task) avoided: HTTP stream paced
      to real time (+0.6 s lead), STOP only for announcements older than 1.5 s
- [x] HA custom integration `custom_components/rtbridge`: config flow (ESPHome device picker + OpenAI key),
      options (model/voice/persona/agent/timeouts/gain/eagerness), `home_assistant(command)` tool →
      `conversation.process` with the chosen agent (built-in intents or hermes). `make ha-deploy` done,
      imports verified inside the HA container
- [x] HA restarted, integration added from the UI (device picked from ESPHome entries, key from
      <config>/rtbridge.env), standalone systemd bridge disabled. Verified by voice 2026-10-03:
      «включи/выключи свет в гостиной» → built-in agent `action_done` in 30 ms → agent confirms;
      «спасибо, пока» → end_conversation → device idle
- [x] HA restarted with: echo guard (mute mic 0.8 s at announcement start), no filler before tool
      calls, farewell guard waits for the transcript, translation fix
- [x] Device crash on every HA reconnect found and fixed: stock `api` sends a VoiceAssistantConfigurationResponse
      with a null `active_wake_words` pointer to a non-owner client → LoadProhibited. Patched copy in
      `sun-wakeword/firmware/components/api/` (fw v18). Worth an upstream PR to esphome/esphome.
- [x] fw v18 + HA restart verified: no crash on HA reconnect; «включи/выключи свет» → tool fires at once,
      «Готово, свет выключен» ~3 s after the user stops; farewell ends the session
- [x] Greeting off by default (collided with users who speak right after the wake word), echo guard 0.5 s
- [x] Stuck-turn watchdog: semantic VAD once stalled 10 s after a complete phrase; if no response
      starts 2 s after speech_stopped the bridge commits the buffer and requests a response
- [x] Kitchen light verified against the recorder DB (off/on/off at 13:01:09/19/29): HA's Russian intents
      match area names literally, so the tool now rewrites declined area names («на кухне» → «на Кухня»)
      from the area registry. Mic is ducked x0.3 while the device speaks (its own voice had leaked back
      into the transcript). NB «свет в гостиной» earlier reported action_done while the entity was
      unavailable after HA restarts — HA does not treat that as an error.
- [x] Backyard lights (`input_boolean.backyard_lights` «Двор освещение») by voice, verified live: the entity
      was not exposed to Assist (exposed it + aliases «свет во дворике/дворик/освещение дворика» in the UI);
      the model now sees the exposed-entity inventory (name, domain, area, state, aliases; scenes marked
      activate-only) in the tool description and names targets exactly; tool result lists targets and flags
      unavailable ones; mic ducking extended 0.8 s past playback end; no tool calls on garbled input
- [x] False «устройство недоступно» on every area command: HA's intent response lists area/device
      targets too, which have no state; only entity targets are checked now. Kitchen (Tapo S210 via
      Matter) verified on/off by voice
- [x] Dashboard «Основная» voice sweep (2026-10-03, states verified in the recorder): кухня ✓, дворик ✓,
      чердак ✓, бойлер ✓, люстра спальни ✓, вентилятор гостиной ✓, свет гостиной ✓, вход кухня ✓,
      автополив ✓, охлаждение спальни ✓, кондиционер вкл/24°/22°/выкл ✓ (new `climate_control` tool;
      the house automation resets the AC to 27° on power-on, the tool re-applies the asked temperature
      2 s later). Not testable: пылесосы (skipped), «Выключить комп» (unavailable), телевизор (androidtv
      integration flaps unavailable while the TV is off). Fixes along the way: entity-name declension
      normalization, duplicate-name hints, direct on/off pre-router for exact names (HA's fan-domain
      rule + broken ru response template), server_vad (semantic VAD split/stalled turns), start-mute
      1.3 s after the wake word, options-flow fix, fw v19 (crash when a client disconnected mid-session).
- [x] Tab «Сервер и комп» (2026-10-03): «включи сервер» / «выключи сервер» → `switch.fumigator` (P110) on/off
      verified; «включи комп» → `script.windows_wake` (WoL) ran, PC came up; «выключи комп» → `button.desktop_
      ramzes_satellite_sleep` pressed (HASS.Agent). Needed: expose script+button to Assist, aliases («Сервер»,
      «Включить комп»/«Комп», «Выключить комп»), bridge: buttons/scripts in the inventory, device_control(press),
      phrase→button/script matching («выключи комп» == alias «Выключить комп»). `switch.tualet_vent` renamed to
      «Вентилятор туалета». Automation `rtbridge_defaults_off_on_start` turns off дворик + охлаждение спальни
      ~50 s after HA start (they restore «on» from the previous run)
- [ ] Known: words spoken while the wake chime is still playing (~0.8 s after the wake word) are often
      lost or garbled (chime + AEC residual). Speak after the chime, or turn off the device's «Wake sound»
      switch. Mic ducking applies only during the agent's own playback for that reason
- [x] Persona moved to the options (tool rules appended from code; a stale full prompt saved by the form is
      ignored); «end after action» option: command → «Готово» → session ends once the confirmation played,
      unless a real transcript arrived meanwhile; idle timeout = 5 s of real silence (not user speech,
      not a response/tool in flight, not playback). Custom wake chime siri-start.mp3 (fw v20)
- [ ] Residual: rare device reboot at session end (lwIP select assert; heap corruption at next
      allocate_buffers_) — 2 in ~40 sessions, both after idle-timeout ends — lwIP select/semaphore assert in tcp_input (not in
      our code; device recovers in ~10 s and the bridge reconnects). Investigate if it becomes frequent.
      Probably the same pthread_join() bug as in the STOP crash below, fixed 2026-12-22: watch whether it comes back
- [x] Far-field hearing (2026-10-03 evening): the bridge's recording was clean but OpenAI heard
      «Выключи свет на кухне» as «Это не всегда» → replaying the recording into a Realtime session
      (`hwtest/rt_replay.py`) showed `noise_reduction: far_field` cutting the turn after 1 s and
      garbling it (near_field: no speech detected at all); without server NR the same stream is
      understood down to −26 dBFS peaks. Dropped NR, server_vad threshold 0.5, AGC capped at x3 with
      the noise floor held ≤ −22 dBFS (a x12 AGC had lifted room noise to full scale and the VAD then
      kept a turn open for 40 s), 12 s turn cap, in_speech counts as busy ≤ 6 s for the idle timer.
      Also: direct on/off router runs on the raw command before area stemming («Двор освещение» was
      being rewritten to «дворик освещение»), device_control refuses generic names («Свет» is the
      toilet switch), STOP is sent ≥0.5 s after the stream is closed (device WDT crash in lwIP when
      STOP tore the socket down under its own read), announcement that never starts → player idle.
- [~] Hermes hand-off lost tasks silently (2026-12-19..21, HA could not resolve the Hermes host): `hermes.py`
      now waits for the webhook's HTTP status, retries only when the message certainly did not get
      through, and the speaker says when it failed. Tests: `tests/test_hermes.py`. Success path confirmed
      by voice 2026-12-22, failure phrase not yet.
      Open: why DNS was broken in the HA container after the Pi reboot
- [x] `wake_chime.wav` (chime template) added to git: `make ha-deploy` (`rsync --delete`) would have removed it
- [x] Wake chime leaked into the mic feed in every session (30 of 30 recordings): the match lands 0.05-0.25 s
      late. Now everything up to the chime end is muted, plus 0.1 s of ringing unless the user is already
      talking (`chime.cut_end`, `tests/test_chime.py`)
- [~] «М?» replaced with «Не поняла»; small talk gets a short normal reply (confirmed by voice). «Не поняла» was
      cut off on real mumbling: «М-да…» was taken for echo although the speaker had said nothing, «А о у» for an
      empty transcript. Rules moved to `transcript.py`, `tests/test_transcript.py`.
      Confirmed by voice («А о у» → «Не поняла»); a lone «да» should now get just «Слушаю»
- [~] False wakes end sooner: 3.5 s with no speech (was 5), 3 s of silence after unrecognised speech, and a
      stranger voice may be dismissed by the model at once. Confirm by voice
- [~] TV not paused on 2026-12-21 17:28 and 19:05 UTC: the androidtv (ADB) entity was unavailable for 18 h (77 min of
      them with the TV on, cause unknown). HA automations (on the Pi, not in this repo): blind pause through
      the TV remote when ADB is down, flag set before the pause, session end cancels a pending ADB check,
      and `androidtv_adb_reconnect` reloads the integration
- [x] Bridge code reloads without an HA restart: `make ha-deploy ha-reload`
- [x] That reload closed Home Assistant's shared Zeroconf (2026-12-22 01:06 UTC, first reload after the device had
      rebooted): no mDNS in all of HA, and pychromecast wrote 1 MB/s of errors to the log. aioesphomeapi took the shared
      instance for its own; now it is handed over explicitly (`VoicePE.start`). An HA restart brings Zeroconf back.
      Confirmed 2026-12-22 12:06 UTC in the same situation: mDNS and the log are fine
- [~] Record what made the wake word fire, to retrain the model on false wakes: firmware keeps the last 2.56 s
      and sends it to the bridge → `wake_clips/` on the Pi → `sun-wakeword/scripts/wake_clips.py`
      (pull / review / score) → `prepare_wake_clips.py` (sun-wakeword/README.md 5.1). Flashed and
      confirmed live 2026-12-22 (2 of 2 wakes saved whole, the model scores them 1.0 offline). By 2026-12-25: 17 real, 5 false.
      Next: collect 30-50 false wakes, retrain (also with more ordinary Russian speech: 15 false wakes in 4.4 h of it)
- [~] The speaker talked to its own echo for 30 s after «Готово» (2026-12-22 00:57 UTC). Echo is now judged by when
      the speech BEGAN (over our playback), not by when its transcript arrived, and tolerates misheard words; the
      session waits for that transcript before deciding that the user goes on; the answer to an echo is held back
      and dropped instead of cancelled too late; the echo is removed from the model's context.
      `tests/test_transcript.py`, `tests/test_openai_rt.py` + a replay against a fake server. Confirm by voice.
      Cost: one or two words said over the speaker are ignored unless they are a command («стоп», «выключи…»)
- [x] «Стоп» while the speaker is talking (2026-12-22 01:09 UTC: not heard). Measured with `make stop-test` at full volume,
      ten «стоп» per channel: the built-in `stop` model scores them 0.03-0.74 over the speaker's voice (0.97-0.99 in
      silence), so its cutoff of 0.5 caught 3 of 10. The speaker's own voice scores ~0, so the cutoff during a reply is now
      0.07 (flashed 2026-12-22): 9 of 10 on the same recording. On 273 recorded replies (13.5 min) that gives three stops: the user's «стоп»,
      the user's «Солнце!» and one false. Somebody else talking over a reply: ~6 % of the phrases stop it. The timer keeps
      0.5. On «стоп» the device now falls silent itself instead of playing the 0.6 s it has buffered. It listens 1 s into
      the reply instead of 2. Tune without flashing: number «Stop word cutoff while speaking».
      Confirmed by voice 2026-12-22 (12:02 UTC, 2.7 s into a reply).
      A lone «стоп» in the transcript ends the session at once (the model's «Пока» took 4.5 s).
      Ruled out: keeping the model on for the whole session (~55 false stops per hour of Russian speech), Vosk small-ru
      on the Pi (grammar mode hears «стоп» everywhere, free mode never).
- [~] A reply that had been generated in full could not be cut by the bridge (`Stream.close(discard=True)` did nothing once the
      stream was closed), and a long one is complete seconds before its end. The firmware covered it by stopping the player 1.5 s
      after its own «стоп», but a «стоп» caught only by the transcript let the reply run on. Fixed, `tests/test_http.py`;
      deployed 2026-12-22 12:06 UTC. To confirm: after the next «стоп» over a long reply the player goes idle within a second
      (`media_player state: 1` in HA's log), it took two
- [~] With the TV on the speaker got in the way (2026-12-24..25): three false wakes in two days, each paused the film, and the
      conversation that followed did not end on «стоп», said about ten times in 173 s. Causes: the wake word model fires on ordinary
      Russian speech (~3 times per hour of it at the working cutoff); the device listens for «стоп» only while it speaks itself; OpenAI needs a
      pause after it and makes «Сидел с глиной за стол» of it when others are talking; once the model did hear «Стоп», and the bridge refused to
      end because the transcript said something else.
      Now a Russian recogniser on the Pi (GigaAM v3 CTC int8 in the speaker-id container, `speaker_id/hear.py`, 0.17 s for 2 s of sound) checks
      what fired the wake word before the TV is paused and before anything goes to OpenAI, and listens for «стоп» all through the
      conversation (`ears.py`, `transcript.stop_in`). The firmware sends the end of the wake clip first: the verdict takes 0.6 s instead of 1.6.
      Measured: of the 22 saved clips all 17 real ones pass and 4 of 5 false ones do not; real ones with a TV 15 / 10 / 5 / 0 dB below the voice pass
      in 100 / 100 / 91 / 63 %; 0 of 38 false wakes provoked with recorded speech pass. «Стоп»: 20 of 20 in the public far-field set (Golos),
      no false one in its 1852 other phrases (1.7 h) nor in 78 min of our own recordings; the conversation of 173 s would have ended after 4; over the
      speaker's own voice 6-8 of 10, next to the 9 of 10 the device catches itself. `tests/test_ears.py`, `tests/test_session.py`, `tests/test_hear.py`.
      To do: deploy (`make speaker-deploy ha-deploy ha-reload`, `make flash`), confirm by voice
- [ ] The limit of the wake check (`WAKE_COST` = 15) rests on five false wakes of our own: look at `cost` in the saved clips again when there are 30
- [ ] End the conversation when somebody resumes the film with the remote (2026-12-25: the speaker went on over it for two minutes)
- [x] A reply cut by its own voice (2026-12-23 22:17 UTC, «…но всё равно», score 0.088 at the cutoff of 0.07). Three such stops in 273 recorded replies at
      0.07 and two at 0.15-0.25, where «стоп» itself drops from 9 to 6 of 10: the cutoff stays
- [ ] Talking over a reply cuts it only while it is still being generated, so in its first seconds; later only «стоп» does.
      Extending it would also let an echo cut replies: measure how often the VAD fires on our own voice first
- [x] What Home Assistant says through the speaker by itself (Hermes' answers, reminders) left the LED ring dark and could not
      be stopped by «стоп» (2026-12-22): the firmware switched both on only from the events of a bridge session. Now every HTTP
      announcement does it (`media_player.on_announcement`); «стоп» leaves `[message]: Stopped by voice` in HA's log.
      Hermes' own voice is not taken for «стоп» (at most 0.004 on four recorded messages, the cutoff is 0.07).
      56 messages in 10 days: median 7 s, the longest 72 s. Confirmed by voice 2026-12-22: a long tale of Hermes stopped 6 s
      in, while still downloading; silent 0.16 s later, no crash
- [ ] The first reply after a restart of the device can stop itself (seen once, 2026-12-22 11:53 UTC, «Передала Гермесу!», score
      0.068 with the cutoff at 0.067): the echo canceller has not adapted yet (docs/hardware.md). 58 equally loud replies in
      the older recordings gave one stop at most. If it repeats: a higher cutoff for the first seconds of speech after a boot
- [x] Cause of the device crash on a media_player STOP found: ESP-IDF's pthread_join() takes any task notification for the
      end of the thread, and ESPHome wakes its main loop with the same one on every API packet, so the reader was deleted in
      the middle of select() (esphome#20125). A long message is still downloading while it plays, so «стоп», the centre
      button or the next message would hit it. The fix of ESPHome 2026.10 (#20326) is backported in
      `sun-wakeword/firmware/patches/`, applied by `make build`. Flashed 2026-12-22 and tested with silent streams stopped while
      still downloading, API packets arriving meanwhile: the old firmware crashed on the first stop, the new one took 31
      in 50 s
- [x] Would «стоп» be heard better with less XMOS processing (AEC only, without noise suppression)? No: the same «стоп» mixed
      into the echo left by each stage is caught 84 % (NS), 75 % (AEC), 84 % (IC) of the time at cutoff 0.1, and NS is the
      best for a quiet one. Without AEC nothing is heard. The stages stay as they were; the switch stays for tests
      (`custom_components/rtbridge/stop_test.py`)
- [ ] «Солнце моё» over a loud reply is caught rarely (2 % on NS, 12 % on IC at the working cutoff; its clips mixed into the
      echo). Add the recorded echo to the training data at the next retraining
- [ ] Our own «стоп» model, trained on «стоп» mixed with the speaker's echo (only if the lower cutoff is not enough)
- [x] Firmware YAML in git was older than the one on the device (mic start 800 ms after the chime, live: 100 ms)
- [ ] Tune first-response latency (semantic VAD eagerness), persona, wolt as a tool
- [ ] Fallback to HA when rtbridge is down (patched fw keeps no fallback pointer — HA gets the
      device back only on its next reconnect)

## Phase 2 — Bridge as a Home Assistant integration
- [ ] Port the prototype into a HA custom integration `el_bridge`
- [ ] Subscribe to the Voice PE `micro_wake_word` / voice event (ESPHome)
- [ ] UDP relay device ⇄ EL WS; audio convert/resample
- [ ] EL API key from HA secrets
- [ ] Wire `client_tool_call` → HA service calls
- [ ] Wire wolt: bridge → local wolt MCP (stdio) → result
- [ ] (optional) hermes actions via MCP

## Phase 3 — Firmware: `el_agent` ESPHome component (in the fork)
- [ ] Scaffold `esphome/components/el_agent/` from `voice_assistant`
- [ ] Start on `micro_wake_word`; stream XMOS-clean mic over UDP to the bridge
- [ ] Play incoming UDP audio via the existing mixer/speaker path
- [ ] Keep playback on the XMOS AEC-reference path (verify no echo)
- [ ] Build + flash a test unit

## Phase 4 — Integration & tuning
- [ ] Full path: wake → bridge → EL → tools → audio back, end to end
- [ ] Validate barge-in (talk over the agent) — AEC quality
- [ ] Agent greets on activation ("привет котик, слушаю тебя")
- [ ] Latency tuning; graceful session start/stop/timeout
- [ ] Fallback: keep stock Assist as a rollback path

## Phase 5 — Tools, persona, polish
- [ ] wolt ordering via tools
- [ ] HA control surface (lights, AC, timers, scenes)
- [ ] Telegram for long/complex info
- [ ] Persona (anime-neko, "ня") via system prompt + voice
- [ ] Cost monitoring (EL per-minute usage)

## Open questions (track answers in docs/architecture.md)
- [ ] Exact ElevenLabs Agent WS audio format + event schema
- [ ] Wake→connect handshake: device-initiated UDP vs HA-pushed start
- [ ] Client tools vs EL-native MCP for wolt (public exposure?)
- [ ] AEC reference path in `el_agent`
