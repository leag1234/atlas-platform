"""Power the on-demand owned server on when a strict request finds it silent.

The owned inference server may be a rented GPU powered off between uses. Its starter is
an operator service on the host, outside Atlas: it alone holds the cloud credentials and
enforces the limits (one start at a time, starts per hour, daily hours, monthly budget).
Atlas never receives those credentials. It only writes a request file in a directory the
operator gives it, and reads the starter's status file there:

    $ATLAS_OWNED_SERVER_STARTER_DIR/request      written by Atlas; its content is ignored
    $ATLAS_OWNED_SERVER_STARTER_DIR/status.json  written by the starter

status.json: ``state`` (``starting``, ``ready``, ``refused``, ``failed`` or ``stopped``),
``updated`` (Unix time of the write), and for ``starting``: ``since`` and
``eta_seconds``; for ``refused``: ``reason`` (``budget`` or ``start_limit``),
``measured``, ``limit``, ``unit``, ``period`` and ``retry_after``; for ``failed``:
``reason`` (``capacity`` when the hosting provider had no machine of that type free,
else absent or ``start_failed``).

D5: the user reads the real outcome. A start the cloud refuses fails within seconds, so
"starting" is answered only for a start at least CONFIRM_SECONDS old, whether this request
asked for it or found it in flight (one chat turn makes several strict calls: the second
read "starting" while the first was still watching, staging 2026-11-17); a failed
start is answered as such (``owned_server_unavailable``) for FAILED_HOLD_SECONDS, without
asking for another start, which would fail the same way and use up the hourly starts
(staging 2026-11-17: four strict requests in 15 s asked for four starts, each refused by
the provider for lack of stock, and each request read "starting"). A refusal (budget cap,
starts per hour) is held the same way for REFUSED_HOLD_SECONDS: one strict turn makes
several strict calls, and each asking again tripped the start limit of the host's
service manager, which then stopped watching for requests (staging 2026-11-20 17:35).

A starter that is configured but does not answer is reported by name
(``owned_server_unavailable``, reason ``starter_unavailable``), never left to the caller,
whose own error then read as a provider failure (staging 2026-11-20 22:57: "Explicit
stop: provider_error" for a strict API request while the starter was down).

Without that setting the owned server is one that is always on (an owner-hosted machine,
2026-12-08): nothing is requested, and a server that is not ready is named
(``owned_server_unavailable``) from its ``/health`` at the server root, as the usual
OpenAI-compatible inference servers serve it: reason ``unreachable`` when nothing answers, ``loading`` when it answers but is
not ready (HTTP 503 while it loads its model). Nothing is sent to any other provider. Only
strict calls reach this module: shared traffic never routes to the owned server, so it
never starts it.
"""

import asyncio
import json
import logging
import os
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import aiohttp

import provider_settings
from packages.owned_server import (
    BUDGET,
    START_LIMIT,
    STARTING,
    UNAVAILABLE,
    OwnedServerUnavailable,
)

SETTING = "ATLAS_OWNED_SERVER_STARTER_DIR"
# Cold start of the staging L4 from stopped, measured 2026-11-15: 115 to 125 s.
START_SECONDS = 120
# How long a new request waits for the starter's first answer.
ANSWER_SECONDS = 3.0
# A "starting" status older than this is stale (the starter gives up at 40 minutes).
STARTING_VALID_SECONDS = 2700
# How long a new start is watched for a quick refusal before "starting" is answered
# (the provider refused for lack of stock 2 s after the start, staging 2026-11-17).
CONFIRM_SECONDS = 8.0
# After a failed start, requests get that failure for this long instead of a new start.
FAILED_HOLD_SECONDS = 300
# After a refusal, requests get that refusal for this long (or until its retry_after, if
# sooner) instead of asking again: a raised cap is seen within this delay.
REFUSED_HOLD_SECONDS = 120
# When the starter does not answer: the client may try again after this many seconds.
SILENT_RETRY_SECONDS = 60


def directory() -> Path | None:
    value = os.environ.get(SETTING, "").strip()
    return Path(value) if value and os.path.isabs(value) else None


async def answers() -> bool:
    """Whether the owned server lists its models within a few seconds."""
    endpoint = provider_settings.owned_endpoint()
    key = provider_settings.owned_api_key()
    try:
        async with aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=5), trust_env=False
        ) as session:
            async with session.get(
                endpoint + "/models",
                headers={"Authorization": "Bearer " + key} if key else {},
                allow_redirects=False,
            ) as response:
                return response.status == 200
    except (aiohttp.ClientError, TimeoutError, OSError):
        return False


# Retry hint of an always-on owned server that is not ready (a model load takes minutes).
NOT_READY_RETRY_SECONDS = 60


async def health() -> str:
    """``ready``, ``loading`` (it answers, not ready) or ``unreachable``, from the
    server's ``/health`` at the root of its endpoint (no key needed)."""
    parts = urlsplit(provider_settings.owned_endpoint())
    try:
        async with aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=5), trust_env=False
        ) as session:
            async with session.get(
                f"{parts.scheme}://{parts.netloc}/health", allow_redirects=False
            ) as response:
                return "ready" if response.status == 200 else "loading"
    except (aiohttp.ClientError, TimeoutError, OSError):
        return "unreachable"


def _number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if value == value else None


def read_status(folder: Path) -> dict[str, Any] | None:
    try:
        value = json.loads((folder / "status.json").read_text()[:4096])
    except (OSError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def request_start(folder: Path) -> float | None:
    """Drop the start request; a pending one is not rewritten. None if it cannot be
    written (the starter is not installed here)."""
    now = time.time()
    try:
        handle = os.open(
            folder / "request", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600
        )
    except FileExistsError:
        return now
    except OSError:
        logging.getLogger(__name__).warning(
            json.dumps({"event": "owned_server_request_failed"})
        )
        return None
    with os.fdopen(handle, "w") as out:
        out.write(f"{int(now)}\n")
    return now


def silent() -> OwnedServerUnavailable:
    """The starter is configured but gives no answer: named, never a provider error."""
    logging.getLogger(__name__).warning(
        json.dumps({"event": "owned_server_starter_silent"})
    )
    return OwnedServerUnavailable(
        UNAVAILABLE, retry_after=SILENT_RETRY_SECONDS, reason="starter_unavailable"
    )


def held_refusal(status: dict[str, Any], now: float) -> OwnedServerUnavailable | None:
    """A recent refusal, answered as such without a new request; None once it is older
    than REFUSED_HOLD_SECONDS or than its own retry_after."""
    if status.get("state") != "refused":
        return None
    updated = _number(status.get("updated"))
    if updated is None or updated > now + 5:
        return None
    age = max(0.0, now - updated)
    retry = _number(status.get("retry_after"))
    hold = (
        min(retry, REFUSED_HOLD_SECONDS)
        if retry and retry > 0
        else REFUSED_HOLD_SECONDS
    )
    if age >= hold:
        return None
    found = answer(status, now)
    if found is not None and found.retry_after is not None:
        found.retry_after = max(1, int(found.retry_after - age))
    return found


def failure(status: dict[str, Any], now: float) -> OwnedServerUnavailable | None:
    """A recent failed start, answered as such; None once FAILED_HOLD_SECONDS passed."""
    if status.get("state") != "failed":
        return None
    updated = _number(status.get("updated"))
    if updated is None or not 0 <= now - updated < FAILED_HOLD_SECONDS:
        return None
    reason = status.get("reason")
    return OwnedServerUnavailable(
        UNAVAILABLE,
        retry_after=max(60, int(updated + FAILED_HOLD_SECONDS - now)),
        reason=reason if isinstance(reason, str) else None,
    )


async def confirmed(
    folder: Path, found: OwnedServerUnavailable | None, since: float
) -> OwnedServerUnavailable | None:
    """A "starting" answer for a start younger than CONFIRM_SECONDS is held back while
    the status is watched: a quick refusal (or the server being ready) replaces it."""
    while (
        found is not None
        and found.code == STARTING
        and time.time() - since < CONFIRM_SECONDS
    ):
        await asyncio.sleep(0.1)
        status = read_status(folder)
        if status is not None:
            found = answer(status, time.time())
    return found


def answer(status: dict[str, Any], now: float) -> OwnedServerUnavailable | None:
    """The answer a status gives, or None (ready, stopped, unreadable, or a failure
    older than FAILED_HOLD_SECONDS)."""
    state = status.get("state")
    if state == "failed":
        return failure(status, now)
    if state == "starting":
        since = _number(status.get("since")) or now
        eta = _number(status.get("eta_seconds")) or START_SECONDS
        if now - since > STARTING_VALID_SECONDS:
            return None
        return OwnedServerUnavailable(
            STARTING, retry_after=max(10, int(since + eta - now))
        )
    if state == "refused" and status.get("reason") in ("budget", "start_limit"):
        retry = _number(status.get("retry_after"))
        unit, period = status.get("unit"), status.get("period")
        return OwnedServerUnavailable(
            BUDGET if status["reason"] == "budget" else START_LIMIT,
            retry_after=int(retry) if retry is not None and retry > 0 else None,
            measured=_number(status.get("measured")),
            limit=_number(status.get("limit")),
            unit=unit if isinstance(unit, str) else None,
            period=period if isinstance(period, str) else None,
        )
    return None


async def ensure() -> None:
    """For a strict call: return when the owned server answers or no starter is
    configured; otherwise ask the starter to power it on and raise its answer
    (starting, a named refusal, or unavailable when the starter does not answer). Returns
    when the starter says the server is ready or stopped, so that the caller reports its
    own error."""
    folder = directory()
    if folder is None:
        served = await health()
        if served == "ready":
            return
        logging.getLogger(__name__).warning(
            json.dumps({"event": UNAVAILABLE, "reason": served})
        )
        raise OwnedServerUnavailable(
            UNAVAILABLE, retry_after=NOT_READY_RETRY_SECONDS, reason=served
        )
    if await answers():
        return
    log = logging.getLogger(__name__)
    status = read_status(folder)
    held = held_refusal(status, time.time()) if status is not None else None
    if held is not None:
        log.info(json.dumps({"event": held.code, "held": True, **held.fields()}))
        raise held
    if status is not None and status.get("state") in ("starting", "failed"):
        found = answer(status, time.time())
        if found is not None:
            since = _number(status.get("since")) or _number(status.get("updated"))
            found = await confirmed(folder, found, since or time.time())
            if found is None:
                return  # the server became ready meanwhile
            log.info(json.dumps({"event": found.code, **found.fields()}))
            raise found
    requested = request_start(folder)
    if requested is None:
        raise silent()
    deadline = time.monotonic() + ANSWER_SECONDS
    while True:
        status = read_status(folder)
        updated = _number(status.get("updated")) if status is not None else None
        if status is not None and updated is not None and updated >= requested - 1:
            # "Starting" is answered only once the start survived its first seconds:
            # a refusal by the cloud provider comes back within them.
            found = await confirmed(folder, answer(status, time.time()), requested)
            state = (read_status(folder) or status).get("state")
            log.info(
                json.dumps(
                    {
                        "event": "owned_server_start_requested",
                        "state": str(state)[:20],
                        **(found.fields() if found is not None else {}),
                    }
                )
            )
            if found is not None:
                raise found
            if state == "failed":
                # An older starter without a hold: still the real outcome.
                raise OwnedServerUnavailable(
                    UNAVAILABLE, retry_after=FAILED_HOLD_SECONDS
                )
            return
        if time.monotonic() >= deadline:
            raise silent()
        await asyncio.sleep(0.1)
