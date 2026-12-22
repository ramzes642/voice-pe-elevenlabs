"""Realtime Voice Bridge: Voice PE ⇄ OpenAI Realtime, with Home Assistant as a tool."""
from __future__ import annotations

from datetime import timedelta
import importlib
import logging
import os
import sys

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.event import async_track_time_interval

from .const import DOMAIN

log = logging.getLogger(__name__)
VIEW_KEY = f"{DOMAIN}_view"
# Conversation transcripts / tool calls are the useful trace of this integration: log them at INFO
# even when HA's default level is WARNING (override with logger: custom_components.rtbridge: warning).
logging.getLogger("custom_components.rtbridge").setLevel(logging.INFO)


RELOAD_FILE = "rtbridge.reload"     # touch <config>/rtbridge.reload → the bridge reloads itself (make ha-reload)
RELOAD_POLL = timedelta(seconds=5)


def load_code():
    """(Re)import the bridge from disk → (bridge module, http module).

    HA imports an integration once per process, so «Reload» used to run the old code and every change
    needed a restart of the whole HA. Not covered, still a restart: this file, config_flow.py,
    manifest.json and the already registered HTTP view (StreamView). If the new code does not import,
    the previous one stays in use."""
    keep = {f"{__name__}.config_flow"}
    old = {n: m for n, m in sys.modules.items() if n.startswith(f"{__name__}.") and n not in keep}
    importlib.invalidate_caches()
    for n in old:
        del sys.modules[n]
    try:
        return importlib.import_module(f"{__name__}.bridge"), importlib.import_module(f"{__name__}.http")
    except Exception:
        for n in [n for n in sys.modules if n.startswith(f"{__name__}.") and n not in keep]:
            del sys.modules[n]
        sys.modules.update(old)
        if f"{__name__}.bridge" not in old:
            raise                      # first start: nothing to fall back to
        log.exception("the new code does not import — keeping the previous version")
        return old[f"{__name__}.bridge"], old[f"{__name__}.http"]


def _reload_stamp(path: str) -> int:
    try:
        return os.stat(path).st_mtime_ns
    except OSError:
        return 0


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    path = hass.config.path(RELOAD_FILE)
    stamp = await hass.async_add_executor_job(_reload_stamp, path)
    code, http = await hass.async_add_executor_job(load_code)
    if not hass.data.get(VIEW_KEY):
        hass.http.register_view(http.StreamView())
        hass.data[VIEW_KEY] = True
    bridge = code.RtBridge(hass, entry)
    await bridge.start()
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = bridge
    entry.async_on_unload(entry.add_update_listener(_update_listener))

    async def _check_reload(_now) -> None:
        if await hass.async_add_executor_job(_reload_stamp, path) == stamp:
            return
        if bridge.session and not bridge.session.ending:
            return                     # do not cut a conversation; checked again in RELOAD_POLL
        log.info("reload requested through %s", RELOAD_FILE)
        hass.config_entries.async_schedule_reload(entry.entry_id)

    entry.async_on_unload(async_track_time_interval(hass, _check_reload, RELOAD_POLL))
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    bridge = hass.data.get(DOMAIN, {}).pop(entry.entry_id, None)
    if bridge:
        await bridge.stop()
    return True


async def _update_listener(hass: HomeAssistant, entry: ConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)
