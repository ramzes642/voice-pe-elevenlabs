"""Deliver a message to Hermes through a HA rest_command and report what really happened."""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Awaitable, Callable

import aiohttp

log = logging.getLogger(__name__)

DELIVERED, FAILED, UNCONFIRMED = "delivered", "failed", "unconfirmed"
RETRY_STATUS = (429, 502, 503)      # refused before the webhook accepted anything
# A spoken hand-off: the user is waiting for the answer. A report: nobody waits, ride out an outage.
VOICE_DELAYS, VOICE_BUDGET = (1.0, 2.0), 8.0
REPORT_DELAYS, REPORT_BUDGET = (2.0, 10.0, 60.0, 300.0), 600.0
ATTEMPT_TIMEOUT = 5.0


async def deliver(call: Callable[[], Awaitable[dict | None]], delays: tuple[float, ...], budget: float,
                  attempt_timeout: float = ATTEMPT_TIMEOUT) -> str:
    """Run `call` (rest_command with return_response) until it is delivered or `budget` s are spent.

    Retried only when the message certainly did not get through (no connection / DNS, RETRY_STATUS).
    After a timeout or a dropped connection Hermes may already have it, and a retry could make it do
    the task twice: that is UNCONFIRMED. rest_command does not raise on HTTP errors, hence the
    status check."""
    deadline = time.monotonic() + budget
    for attempt in range(len(delays) + 1):
        try:
            res = await asyncio.wait_for(call(), max(0.1, min(attempt_timeout, deadline - time.monotonic())))
            status = (res or {}).get("status")
            if status is None:
                log.warning("hermes hand-off: no HTTP status in the reply")
                return UNCONFIRMED
            if 200 <= status < 300:
                return DELIVERED
            why, retry = f"HTTP {status}", status in RETRY_STATUS
            outcome = UNCONFIRMED if status == 504 else FAILED
        except Exception as e:  # noqa: BLE001 - never break the voice session
            # rest_command wraps aiohttp errors into HomeAssistantError; our own wait_for timeout is a
            # bare TimeoutError (its __cause__ is a CancelledError, which says nothing).
            cause = e if isinstance(e, TimeoutError) else e.__cause__ or e
            why = f"{type(cause).__name__}: {cause}"
            retry = isinstance(cause, aiohttp.ClientConnectorError)
            maybe_sent = isinstance(cause, (TimeoutError, aiohttp.ClientError, ValueError)) and not retry
            outcome = UNCONFIRMED if maybe_sent else FAILED
        last = not retry or attempt == len(delays) or time.monotonic() + delays[attempt] >= deadline
        log.warning("hermes hand-off attempt %d: %s%s", attempt + 1, why, "" if last else " — retrying")
        if last:
            return outcome
        await asyncio.sleep(delays[attempt])
    return FAILED
