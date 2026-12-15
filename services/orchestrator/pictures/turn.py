"""The picture turn: four drafts by the painter, finished by code, shown together.

1. Checklist of the request (fast public profile, JSON, a few seconds).
2. Four drafts in parallel by the painter role (sampling 0.7), with the
   living map of the characters asked at the same time. With spare drafts
   configured, one or two more start with them and the first four painted
   are kept: the others are stopped.
3. Each finished draft goes through the code steps in the picture worker
   (chain.py) as soon as it arrives.
4. The finished candidates are ordered (fewest failed checks first) and shown
   as one numbered contact sheet, the suggested one first and framed; the
   suggested one becomes the conversation's drawing artifact, so a follow-up
   change applies to it until the user chooses another (choice.py).

Every call shares one ceiling (0.10 EUR by default, the chat turn ceiling).
D5: a budget or quota refusal from any call ends the turn with the measured
refusal; a provider failure drops only that draft; with no draft left, the
drawing failure sentence. After the soft deadline the turn keeps what is
finished.
"""

from __future__ import annotations

import asyncio
import io
import logging
import os
import re
import time
import unicodedata
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from decimal import ROUND_FLOOR, Decimal
from typing import Any

from packages.artifact_source import Block, prepare, title_of
from packages.file_intent import requests_file_delivery
from packages.limits import LimitError
from packages.profiles import picture_profile
from packages.user_errors import app_failure, app_quota
from services.orchestrator.pictures import (
    animal_kit_enabled,
    bounded_contours_enabled,
    brief_plan_enabled,
    checklist,
    cpu_enabled,
    enabled,
    ordering,
    painter,
    spare_drafts,
    store,
)
from services.orchestrator.pictures.routes import choice_url
from services.orchestrator.pictures.svg_text import extract_svg, salvage
from services.orchestrator.pictures.texts import answer_language, checklist_texts, text
from services.orchestrator.pictures.worker import PictureJobError, run_job

LOGGER = logging.getLogger(__name__)
FILE_NAME = re.compile(
    r"(?<![\w.-])([A-Za-z0-9][A-Za-z0-9_-]{0,127}\.(?:svg|png|jpe?g|webp|gif))(?![\w-])",
    re.IGNORECASE,
)
CEILING = Decimal("0.10")
CEILING_LIMIT = Decimal("0.30")
CHECKLIST_BUDGET = Decimal("0.01")
LIVING_BUDGET = Decimal("0.005")
# Below this a draft cannot be written (spike: 0.0094 to 0.0105 EUR each).
MINIMUM_DRAFT_BUDGET = Decimal("0.008")
# A spare draft is started only while every draft keeps at least this share,
# what the gateway reserves for a draft's whole output room (MAX_TOKENS and
# the prompt): with less, the gateway lowers the draft's output limit and cuts
# long drafts (2026-11-14: a 0.0229 EUR share became a 9000-token limit). A
# draft actually costs 0.009 to 0.021 EUR, median 0.0135 with the short plan.
SPARE_DRAFT_SHARE = Decimal("0.028")
CHECKLIST_SECONDS = 25.0
LIVING_SECONDS = 15.0
# The painter keeps going until this many seconds after the drafts started;
# after it, the turn keeps the drafts already finished (at least one).
SOFT_SECONDS = 120.0
DRAFT_SECONDS = 240.0
DEADLINE_MARGIN = 20.0
# A drawing by code after the image model missed a checked statement starts
# only with this much time left beyond the painter's soft deadline.
CODE_INSTEAD_MARGIN = 40.0
# Refusals that end the turn with their measurements (D5), never a failure.
REFUSALS = frozenset(
    {
        "cost_budget",
        "cost",
        "daily_budget",
        "quota_exhausted",
        "quota_exceeded",
        "provider_quota",
    }
)
# A draft that exhausts its own share of the turn's ceiling (a long draft and
# its recovery) is dropped like a failed draft: the ceiling is the turn's own
# split, not the user's budget, which the early refusal and the caller check.
DRAFT_SHARE = frozenset({"cost_budget", "cost"})
PHOTO = re.compile(
    r"(?i)\b(photo\w*|fotogra\w*|fotos?|r[ée]alistes?|realistic\w*|realisti\w*"
    r"|realistas?|realistisch\w*)\b"
)

Complete = Callable[[dict[str, Any], float], Awaitable[dict[str, Any]]]


def turn_ceiling() -> Decimal:
    """Ceiling of every call of one picture turn (ATLAS_PICTURE_TURN_EUR,
    default 0.10 EUR as the chat turn, at most 0.30)."""
    raw = os.environ.get("ATLAS_PICTURE_TURN_EUR", "").strip()
    try:
        value = Decimal(raw) if raw else CEILING
    except ArithmeticError:
        return CEILING
    if not value.is_finite() or value <= 0:
        return CEILING
    return min(value, CEILING_LIMIT)


def soft_seconds() -> float:
    """Painting time after which the finished drafts are kept
    (ATLAS_PICTURE_SOFT_SECONDS, 30 to 240; default 120 as in the design note)."""
    try:
        value = float(os.environ.get("ATLAS_PICTURE_SOFT_SECONDS", "") or SOFT_SECONDS)
    except ValueError:
        return SOFT_SECONDS
    return min(max(value, 30.0), 240.0)


async def _gateway(payload: dict[str, Any], seconds: float) -> dict[str, Any]:
    from packages.ports import atlas_ports
    from services.orchestrator.model import GatewayModel

    return await GatewayModel.post(
        os.environ.get("ATLAS_GATEWAY_URL", atlas_ports().url("gateway"))
        + "/agent/complete",
        payload,
        seconds,
    )


def profiles() -> tuple[str, str] | None:
    """(checklist profile, painter profile), or None when a step is not enabled."""
    checklist_profile = picture_profile("picture_checklist")
    painter_profile = picture_profile("picture_painter")
    if checklist_profile is None or painter_profile is None:
        return None
    return checklist_profile, painter_profile


def available() -> bool:
    """The picture turn can run here (flag on and both profiles enabled)."""
    return enabled() and profiles() is not None


def photo_requested(request_text: str) -> bool:
    return PHOTO.search(request_text) is not None


@dataclass
class Spend:
    """One counter for every call of the turn, bounded by the ceiling."""

    ceiling: Decimal
    spent: Decimal = Decimal(0)
    reserved_unknown: Decimal = Decimal(0)
    tokens_in: int = 0
    tokens_out: int = 0
    models: list[str] = field(default_factory=list)

    def settle(self, reply: dict[str, Any]) -> None:
        self.spent += Decimal(str(reply.get("cost_eur") or 0))
        usage = reply.get("usage")
        if isinstance(usage, dict):
            self.tokens_in += int(usage.get("prompt_tokens") or 0)
            self.tokens_out += int(usage.get("completion_tokens") or 0)
        if reply.get("provider_model"):
            self.models.append(str(reply["provider_model"]))

    @property
    def total(self) -> Decimal:
        return self.spent + self.reserved_unknown

    def remaining(self) -> Decimal:
        return max(Decimal(0), self.ceiling - self.total)


def affordable_spares(left: Decimal) -> int:
    """Spare drafts the allowance left can pay without shrinking any draft's
    share below SPARE_DRAFT_SHARE (fewer than configured, possibly none)."""
    spares = spare_drafts()
    while spares and (left - LIVING_BUDGET) / (painter.DRAFTS + spares) < (
        SPARE_DRAFT_SHARE
    ):
        spares -= 1
    return spares


@dataclass
class Draft:
    index: int
    painting: bool = True
    result: dict[str, Any] | None = None
    error: str = ""
    # A spare draft stopped because four others were painted: not a failure.
    spare_stopped: bool = False


class Refused(Exception):
    """A budget or quota refusal (D5): the turn ends with it."""

    def __init__(self, error: BaseException) -> None:
        super().__init__(str(error))
        self.error = error


def _code(error: BaseException) -> str:
    code = getattr(error, "code", None)
    if isinstance(code, str):
        return code
    message = str(error)
    return message if message.isidentifier() else type(error).__name__


def _refusal(error: BaseException) -> bool:
    return _code(error) in REFUSALS


def _budget(value: Decimal) -> str:
    return str(value.quantize(Decimal("0.0001"), rounding=ROUND_FLOOR))


async def _status(key: str, language: str, **values: object) -> None:
    from services.orchestrator.stream_client import sink_context

    sink = sink_context.get()
    if sink is not None:
        await sink(
            {
                "phase": "artifact_progress",
                "description": text(language, key, found=None, **values),
            }
        )


async def _checklist(
    request_text: str, profile: str, spend: Spend, complete: Complete
) -> dict[str, Any] | None:
    for temperature in checklist.CHECKLIST_TEMPERATURES:
        payload = {
            "messages": checklist.checklist_messages(request_text),
            "tools": [],
            "response_format": {"type": "json_object"},
            "profile": profile,
            "max_tokens": checklist.CHECKLIST_MAX_TOKENS,
            "timeout": CHECKLIST_SECONDS,
            "budget_eur": _budget(min(CHECKLIST_BUDGET, spend.remaining())),
            "sampling_temperature": temperature,
            "single_attempt": True,
            "local_enabled": False,
        }
        try:
            reply = await complete(payload, CHECKLIST_SECONDS + 5)
        except Exception as error:  # noqa: BLE001 - the second try, then no checklist
            if _refusal(error) and _code(error) not in DRAFT_SHARE:
                raise
            if _code(error) in DRAFT_SHARE:
                spend.reserved_unknown += CHECKLIST_BUDGET
            LOGGER.warning("picture_checklist_failed code=%s", _code(error))
            continue
        spend.settle(reply)
        ck, _ = checklist.parse_checklist(str(reply.get("text") or ""), request_text)
        if ck is not None:
            return ck
    return None


async def _living(
    request_text: str,
    ck: dict[str, Any],
    profile: str,
    spend: Spend,
    complete: Complete,
) -> dict[str, bool]:
    messages = checklist.living_messages(request_text, ck)
    if messages is None:
        return {}
    payload = {
        "messages": messages,
        "tools": [],
        "response_format": {"type": "json_object"},
        "profile": profile,
        "max_tokens": checklist.LIVING_MAX_TOKENS,
        "timeout": LIVING_SECONDS,
        "budget_eur": _budget(min(LIVING_BUDGET, spend.remaining())),
        "single_attempt": True,
        "local_enabled": False,
    }
    try:
        reply = await complete(payload, LIVING_SECONDS + 5)
    except Exception as error:  # noqa: BLE001 - every character then counts as living
        if _refusal(error) and _code(error) not in DRAFT_SHARE:
            raise
        # Its own small share spent (a recovery it could not pay): the map is
        # optional, the turn goes on; what it may have cost is kept.
        if _code(error) in DRAFT_SHARE:
            spend.reserved_unknown += LIVING_BUDGET
        LOGGER.warning("picture_living_failed code=%s", _code(error))
        return checklist.parse_living(None, ck)
    spend.settle(reply)
    return checklist.parse_living(str(reply.get("text") or ""), ck)


async def draw(
    request_text: str,
    language: str,
    *,
    ceiling: Decimal = CEILING,
    deadline: float | None = None,
    complete: Complete | None = None,
    errors: list[str] | None = None,
) -> tuple[list[dict[str, Any]], Spend, dict[str, Any] | None, dict[str, float]]:
    """(ordered candidates, spend, checklist, timings) of one picture request.

    Raises Refused for a budget or quota refusal (D5).
    """
    call = complete or _gateway
    chosen = profiles()
    if chosen is None:
        raise RuntimeError("pictures_unavailable")
    checklist_profile, painter_profile = chosen
    spend = Spend(ceiling)
    errors = errors if errors is not None else []
    timings: dict[str, float] = {}
    started = time.monotonic()
    end = deadline if deadline is not None else started + DRAFT_SECONDS + 60
    await _status("reading", language)
    try:
        ck = await _checklist(request_text, checklist_profile, spend, call)
    except Exception as error:
        if _refusal(error):
            raise Refused(error) from error
        raise
    timings["checklist"] = (time.monotonic() - started) * 1000
    if ck is None:
        errors.append("picture_checklist_empty")
        ck = {"genre": "scene", "things": [], "relations": [], "actions": []}
    await _status("drawing", language)
    living_task = asyncio.create_task(
        _living(request_text, ck, checklist_profile, spend, call)
    )
    per_draft = (spend.remaining() - LIVING_BUDGET) / painter.DRAFTS
    if per_draft < MINIMUM_DRAFT_BUDGET:
        # D5: what is left of the turn's allowance cannot pay for the drafts.
        from services.orchestrator.loop import GatewayError

        needed = int(
            (MINIMUM_DRAFT_BUDGET * painter.DRAFTS + LIVING_BUDGET) * 1_000_000
        )
        left = int(spend.remaining() * 1_000_000)
        raise Refused(
            GatewayError(
                "cost_budget",
                429,
                f"Cost reservation: {needed} microEUR, remaining limit {left} "
                f"microEUR; request ceiling {ceiling} EUR",
            )
        )
    # Spare drafts: the slowest drafts (a long reasoning, a failed stream) no
    # longer set the wait; the first four painted are kept.
    spares = affordable_spares(spend.remaining())
    if spares:
        per_draft = (spend.remaining() - LIVING_BUDGET) / (painter.DRAFTS + spares)
    messages = painter.messages(
        request_text,
        ck,
        animal_kit=animal_kit_enabled(),
        brief=brief_plan_enabled(),
        texts=checklist_texts(ck),
    )
    drafts = [Draft(index) for index in range(painter.DRAFTS + spares)]
    living: dict[str, bool] | None = None
    living_lock = asyncio.Lock()
    finished = 0
    painted = 0
    tasks: dict[asyncio.Task[None], Draft] = {}

    def stop_spares() -> None:
        """Four drafts painted: stop the ones still painting."""
        for task, other in tasks.items():
            if other.painting and not task.done():
                other.spare_stopped = True
                task.cancel()

    async def living_map() -> dict[str, bool]:
        nonlocal living
        async with living_lock:
            if living is None:
                living = await living_task
            return living

    async def one(draft: Draft) -> None:
        nonlocal finished, painted
        seconds = max(30.0, min(DRAFT_SECONDS, end - time.monotonic() - 10))
        payload = {
            "messages": messages,
            "tools": [],
            "profile": painter_profile,
            "max_tokens": painter.MAX_TOKENS,
            "produces_files": True,
            "timeout": min(seconds, 290.0),
            "budget_eur": _budget(per_draft),
            "sampling_temperature": painter.TEMPERATURE,
            # No recovery on another role: a draft that fails is dropped.
            "single_attempt": True,
            "local_enabled": False,
        }
        try:
            reply = await call(payload, seconds + 10)
        except asyncio.CancelledError:
            # A cancelled call may still be billed: keep its whole reservation.
            spend.reserved_unknown += per_draft
            raise
        spend.settle(reply)
        draft.painting = False
        svg, how = salvage(extract_svg(str(reply.get("text") or "")))
        if svg is None:
            draft.error = "picture_draft_" + how.split(" ")[0]
            return
        painted += 1
        if spares and painted == painter.DRAFTS:
            stop_spares()
        result = await run_job(
            "draft",
            {
                "svg": svg,
                "checklist": ck,
                "living": await living_map(),
                "animal_kit": animal_kit_enabled(),
                "bounded_contours": bounded_contours_enabled(),
                "labels_group": painter.labels_group(ck),
                "texts": checklist_texts(ck),
            },
        )
        if not isinstance(result, dict):
            draft.error = "picture_draft_invalid"
            return
        draft.result = result
        finished += 1
        await _status("drawing_done", language, done=finished)

    painting_started = time.monotonic()
    tasks.update({asyncio.create_task(one(draft)): draft for draft in drafts})
    refusal: BaseException | None = None
    pending = set(tasks)
    try:
        while pending:
            now = time.monotonic()
            soft = painting_started + soft_seconds()
            if now >= soft and any(not d.painting and not d.error for d in drafts):
                # Past the soft deadline: stop what is still painting, let the
                # drafts already being finished by code complete.
                for task in list(pending):
                    if tasks[task].painting:
                        task.cancel()
            if now >= end:
                break
            wait = (soft - now) if now < soft else (end - now)
            done, pending = await asyncio.wait(
                pending, timeout=max(0.5, wait), return_when=asyncio.FIRST_COMPLETED
            )
            for task in done:
                draft = tasks[task]
                if task.cancelled():
                    if not draft.spare_stopped:
                        draft.error = draft.error or "picture_draft_cancelled"
                    continue
                failure = task.exception()
                if failure is None:
                    continue
                if _refusal(failure) and _code(failure) not in DRAFT_SHARE:
                    refusal = refusal or failure
                    for other in pending:
                        other.cancel()
                    continue
                draft.error = "picture_draft_" + _code(failure)
                LOGGER.warning(
                    "picture_draft_failed index=%d code=%s", draft.index, _code(failure)
                )
    finally:
        for task in pending:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if not living_task.done():
            living_task.cancel()
        await asyncio.gather(living_task, return_exceptions=True)
    timings["drafts"] = (time.monotonic() - painting_started) * 1000
    if refusal is not None:
        raise Refused(refusal)
    for draft in drafts:
        if draft.result is None and draft.error:
            errors.append(draft.error)
        elif draft.result is None and not draft.spare_stopped:
            errors.append("picture_draft_timeout")
    results = [d.result for d in drafts if d.result is not None]
    order = ordering.rank([result["measure"] for result in results])
    timings["total"] = (time.monotonic() - started) * 1000
    return [results[i] for i in order[: painter.DRAFTS]], spend, ck, timings


async def _store_image(image: dict[str, Any]) -> str:
    from services.orchestrator import image_store

    url = "data:" + str(image["mime"]) + ";base64," + str(image["data"])
    return await asyncio.to_thread(image_store.store, url)


def _base(urls: list[str]) -> str:
    # The stored picture's own address: an API key has its own (image_store.link_base).
    return urls[0].rsplit("/images/", 1)[0]


def picture_links(picture_set: store.PictureSet, urls: list[str]) -> list[str]:
    """The choice links of a set (one per candidate)."""
    base = _base(urls)
    return [
        choice_url(base, picture_set.set_id, n)
        for n in range(1, len(picture_set.candidates) + 1)
    ]


def _answer(
    language: str,
    request_text: str,
    picture_set: store.PictureSet,
    urls: list[str],
    sheet_url: str,
    footer: str,
    note: str = "",
    partial: bool = True,
    alone: bool = False,
) -> str:
    count = 1 if alone else len(picture_set.candidates)
    base = _base(urls)
    cpu = picture_set.engine == "cpu"
    parts: list[str] = []
    if count == 1:
        parts.append(text(language, "single"))
    else:
        parts.append(text(language, "cpu_intro" if cpu else "intro", n=count))
    if alone:
        pass
    elif partial and cpu and count < cpu_pictures():
        parts.append(text(language, "cpu_partial_one"))
    elif partial and not cpu and count < painter.DRAFTS:
        parts.append(
            text(language, "partial_one")
            if count == 1
            else text(language, "partial", n=count)
        )
    if photo_requested(request_text):
        parts.append(text(language, "cpu_photo" if cpu else "photo"))
    if note:
        parts.append(note)
    lines = [" ".join(parts)]
    alt = text(language, "sheet", n=count) if count > 1 else picture_set.title
    lines.append(f"![{alt}]({sheet_url})")
    if count > 1:
        links = " · ".join(
            f"[{text(language, 'label', n=n)}]({choice_url(base, picture_set.set_id, n)})"
            for n in range(1, count + 1)
        )
        lines.append(f"{text(language, 'links')} {links}")
        lines.append(text(language, "hint"))
    if footer:
        lines.append(footer)
    return "\n\n".join(lines)


def _file_requested(request: Any) -> bool:
    from services.orchestrator import request_router

    decision = request_router.decision(request)
    if decision is not None:
        return (
            decision.kind == "file"
            or bool(decision.file_format)
            or (
                decision.kind == "drawing" and requests_file_delivery(request.user_text)
            )
        )
    return requests_file_delivery(request.user_text)


WANTS_SVG_KEY = "picture_wants_svg"


def _wants_svg(request: Any) -> bool:
    """The request (or the router decision) asks for an SVG / vector file."""
    from services.orchestrator import request_router

    # A redraw asked as a vector by the follow-up path, or "SVG" in the words:
    # neither depends on the model router being on.
    if getattr(request, "__dict__", {}).get(WANTS_SVG_KEY):
        return True
    if re.search(r"(?i)\bsvg\b", str(getattr(request, "user_text", ""))):
        return True
    decision = request_router.decision(request)
    if decision is not None and decision.file_format == "svg":
        return True
    match = FILE_NAME.search(str(request.user_text))
    return match is not None and match.group(1).lower().endswith(".svg")


def file_line(
    artifact_id: str,
    version: int,
    filename: str,
    language: str = "en",
    *,
    found: str | None = None,
) -> str:
    prefix = f"/api/atlas/artifacts/{artifact_id}/versions/{version}"
    label = text(language, "download", found=found, filename=filename)
    return f"**{filename}** · [{label}]({prefix}/download)"


def _slug(title: str, default: str) -> str:
    ascii_title = (
        unicodedata.normalize("NFKD", title).encode("ascii", "ignore").decode("ascii")
    )
    slug = re.sub(r"[^a-z0-9]+", "-", ascii_title.casefold()).strip("-")[:60]
    return slug or default


def _export_name(request_text: str, title: str, extension: str) -> str:
    match = FILE_NAME.search(request_text)
    if match:
        stem = match.group(1).rsplit(".", 1)[0]
        # The extension is always the real format of the bytes: a code drawing
        # asked as "fox.gif" is saved as "fox.svg", never as an SVG named .gif.
        if match.group(1).rsplit(".", 1)[1].lower() == extension:
            return match.group(1)
        return f"{stem}.{extension}"
    return f"{_slug(title, 'picture')}.{extension}"


def picture_extension(picture_set: store.PictureSet) -> str:
    """The real format of a picture's file: SVG for a drawing made by code, PNG
    for a picture from the image model (its SVG only wraps the raster image,
    staging -210: offered as ".svg" while the export said it was a raster)."""
    return "svg" if picture_set.engine == "code" or picture_set.by_code else "png"


def _standalone_svg(content: bytes) -> bytes:
    from packages.artifact_source import drawing_source

    svg = drawing_source(content.decode("utf-8"))
    opening = re.match(r"(?is)<svg\b[^>]*>", svg)
    if opening and "xmlns" not in opening.group(0):
        svg = f'{svg[:4]} xmlns="http://www.w3.org/2000/svg"{svg[4:]}'
    return svg.encode("utf-8")


def export_picture(
    request: Any,
    item: Any,
    picture_set: store.PictureSet,
    *,
    requested_svg: bool,
) -> str | None:
    """Store the picture the person sees as a downloadable image version."""
    from services.orchestrator import artifact_store
    from services.orchestrator.artifact_store import ArtifactError

    owner = str(getattr(request, "artifact_owner", "") or "")
    if not owner or not picture_set.artifact_id:
        return None
    try:
        current = artifact_store.read(
            picture_set.artifact_id, owner, picture_set.artifact_version
        )
    except ArtifactError as error:
        item.erreurs.append("picture_export_" + error.code)
        return None
    if picture_extension(picture_set) == "svg":
        extension = "svg"
        content = _standalone_svg(current.content)
    else:
        extension = "png"
        requested_file = FILE_NAME.search(str(request.user_text))
        requested_extension = (
            requested_file.group(1).rsplit(".", 1)[1].lower()
            if requested_file is not None
            else None
        )
        if requested_extension in {"jpg", "jpeg", "webp", "gif"}:
            extension = requested_extension
        image = store.image_bytes(store.current_image_key(picture_set))
        if image is None:
            item.erreurs.append("picture_export_unavailable")
            return None
        content = image
        if requested_extension in {"jpg", "jpeg", "webp", "gif"}:
            from PIL import Image

            try:
                with Image.open(io.BytesIO(image)) as source:
                    converted = (
                        source.convert("RGB")
                        if requested_extension in {"jpg", "jpeg"}
                        else source
                    )
                    buffer = io.BytesIO()
                    converted.save(
                        buffer,
                        format={
                            "jpg": "JPEG",
                            "jpeg": "JPEG",
                            "webp": "WEBP",
                            "gif": "GIF",
                        }[requested_extension],
                    )
                    content = buffer.getvalue()
            except Exception:
                item.erreurs.append("picture_export_unavailable")
                return None
    requested_file = FILE_NAME.search(str(request.user_text))
    filename = _export_name(
        str(request.user_text), picture_set.title or current.filename, extension
    )
    if requested_file is not None and requested_file.group(1).lower().endswith(
        f".{extension}"
    ):
        filename = requested_file.group(1)
    elif requested_file is not None:
        filename = f"{requested_file.group(1).rsplit('.', 1)[0]}.{extension}"
    try:
        stored = artifact_store.create(
            owner,
            picture_set.title,
            filename,
            content,
            str(getattr(item, "request_id", "") or "picture-export"),
        )
    except ArtifactError as error:
        item.erreurs.append("picture_export_" + error.code)
        return None
    export_id = str(stored["id"])
    version = int(stored["version"])
    picture_set.file_requested = True
    store.update(picture_set)
    language = answer_language(picture_set.language, request.lang)
    line = file_line(export_id, version, filename, language)
    if extension == "png" and requested_svg:
        return f"{text(language, 'raster_export')}\n\n{line}"
    return line


def cpu_pictures() -> int:
    from services.orchestrator.pictures.cpu_turn import CANDIDATES

    return CANDIDATES


async def _cpu_first(
    request_text: str,
    language: str,
    ceiling: Decimal,
    deadline: float,
    complete: Complete | None,
    errors: list[str],
) -> tuple[Any, Spend]:
    """(the CPU server's drawing or None, its spend). None: paint by code
    (flag off, or the server cannot answer this turn: logged, not shown)."""
    spend = Spend(ceiling)
    if not cpu_enabled():
        return None, spend
    from services.orchestrator.pictures import cpu_turn

    try:
        drawing = await cpu_turn.draw(
            request_text,
            language,
            spend,
            deadline=deadline,
            complete=complete or _gateway,
            errors=errors,
            # Retries of a checked statement leave a drawing by code its time.
            retry_end=deadline - (soft_seconds() + CODE_INSTEAD_MARGIN)
            if available()
            else None,
        )
    except cpu_turn.CpuLate as late:
        # Too late for painting by code to fit the turn: said, not waited for.
        LOGGER.warning("picture_cpu_late code=%s spent_eur=%s", late.code, spend.total)
        errors.append("picture_cpu_late")
        return cpu_turn.CpuDrawing(late=True), spend
    except cpu_turn.CpuUnavailable as unavailable:
        LOGGER.warning(
            "picture_cpu_fallback code=%s spent_eur=%s", unavailable.code, spend.total
        )
        errors.append("picture_cpu_fallback")
        return None, spend
    return drawing, spend


async def _code_instead(
    request_text: str,
    language: str,
    checks: list[str],
    spend: Spend,
    deadline: float,
    complete: Complete | None,
    errors: list[str],
) -> tuple[list[dict[str, Any]], dict[str, Any] | None, dict[str, float]] | None:
    """(the drawings by code that pass `checks`, checklist, timings), or None.

    The image model missed a checked statement on every attempt ("a bicycle
    with five wheels": two wheels each time). Painting by code names every
    counted part in its own group and its judge counts them; each finished
    drawing
    is then checked by the same vision call as the CPU pictures, and only
    those that pass are kept. Skipped (None) when the painter is off, the
    time or the turn's allowance left cannot hold four drafts, or every
    drawing fails; a budget or quota refusal of the person still ends the
    turn (D5)."""
    from services.orchestrator.loop import GatewayError
    from services.orchestrator.pictures import cpu_checks

    if not available():
        return None
    if deadline - time.monotonic() < soft_seconds() + CODE_INSTEAD_MARGIN:
        errors.append("picture_code_instead_late")
        return None
    needed = MINIMUM_DRAFT_BUDGET * painter.DRAFTS + LIVING_BUDGET + CHECKLIST_BUDGET
    if spend.remaining() < needed + cpu_checks.CHECK_BUDGET:
        errors.append("picture_code_instead_budget")
        return None
    call = complete or _gateway
    try:
        candidates, code_spend, ck, timings = await draw(
            request_text,
            language,
            ceiling=spend.remaining() - cpu_checks.CHECK_BUDGET,
            deadline=deadline,
            complete=call,
            errors=errors,
        )
    except Refused as refused:
        if _code(refused.error) not in DRAFT_SHARE:
            raise
        errors.append("picture_code_instead_" + _code(refused.error))
        return None
    except (GatewayError, LimitError) as error:
        # The turn's own split (what is left of its allowance) is no refusal
        # of the person's budget: the CPU pictures are kept.
        if _refusal(error) and _code(error) not in DRAFT_SHARE:
            raise
        errors.append("picture_code_instead_" + _code(error))
        return None
    except (RuntimeError, ValueError, OSError, PictureJobError) as error:
        errors.append("picture_code_instead_" + _code(error))
        return None
    spend.spent += code_spend.total
    spend.tokens_in += code_spend.tokens_in
    spend.tokens_out += code_spend.tokens_out
    spend.models.extend(code_spend.models)
    profile = picture_profile("picture_rewrite")
    drawn = [
        c
        for c in candidates
        if isinstance(c.get("image"), dict) and c["image"].get("mime") == "image/png"
    ]
    if profile is None or not drawn:
        return None
    results = await asyncio.gather(
        *(
            cpu_checks.unmet(
                checks, str(c["image"]["data"]), profile, spend, call, errors
            )
            for c in drawn
        )
    )
    good = []
    for candidate, unmet in zip(drawn, results):
        if unmet == []:
            candidate["unmet"] = []
            good.append(candidate)
    if not good:
        errors.append("picture_code_instead_unmet")
        return None
    return good, ck, timings


async def process_picture_turn(
    request: Any,
    item: Any,
    *,
    cost_limit: Decimal | None = None,
    wall_clock_limit: float | None = None,
    store_artifact: bool = True,
    complete: Complete | None = None,
) -> None:
    """Draw, finish, store and answer one picture request (item is filled)."""
    from services.orchestrator import artifact_store
    from services.orchestrator.app_turn import DEFAULT_TITLES
    from services.orchestrator.artifact_store import ArtifactError
    from services.orchestrator.artifact_tools import footer as artifact_footer
    from services.orchestrator.loop import GatewayError

    started = time.monotonic()
    language = request.lang if request.lang in ("en", "fr", "de", "es", "it") else "en"
    request_text = request.user_text
    item.task_type = "drawing"
    own = turn_ceiling()
    ceiling = min(own, cost_limit) if cost_limit is not None else own
    limit = request.timeout_seconds if wall_clock_limit is None else wall_clock_limit
    deadline = started + max(60.0, limit - DEADLINE_MARGIN)
    errors: list[str] = []
    cpu: Any = None
    wants_svg = _wants_svg(request)
    # The image model missed a checked statement on every attempt and a
    # drawing by code passes it: (statements, attempts, language) for the note.
    instead: tuple[list[str], int, str] | None = None
    try:
        if not wants_svg:
            cpu, spend = await _cpu_first(
                request_text, language, ceiling, deadline, complete, errors
            )
        else:
            cpu = None
            spend = Spend(ceiling=ceiling)
        if cpu is not None:
            candidates, ck, timings = cpu.candidates, None, dict(cpu.timings)
            if cpu.unsatisfied and cpu.rewrite is not None:
                by_code = await _code_instead(
                    request_text,
                    language,
                    cpu.rewrite.checks,
                    spend,
                    deadline,
                    complete,
                    errors,
                )
                if by_code is not None:
                    missed = [
                        c
                        for c in cpu.rewrite.checks
                        if any(c in (k.get("unmet") or []) for k in cpu.candidates)
                    ]
                    instead = (
                        missed or cpu.rewrite.checks,
                        cpu.attempts,
                        cpu.language,
                    )
                    candidates, ck, code_timings = by_code
                    timings.update({"code_" + k: v for k, v in code_timings.items()})
                    cpu = None
        else:
            spent_first = spend.total
            candidates, spend, ck, timings = await draw(
                request_text,
                language,
                ceiling=ceiling - spent_first,
                deadline=deadline,
                complete=complete,
                errors=errors,
            )
            # What a CPU attempt spent before painting by code took over.
            spend.spent += spent_first
    except Refused as refused:
        item.erreurs.extend(errors)
        cause = refused.error
        if isinstance(cause, (GatewayError, LimitError)):
            raise cause from None
        raise GatewayError(_code(cause), 429) from None
    except (GatewayError, LimitError) as error:
        if error.code in REFUSALS:
            raise
        item.erreurs.extend([*errors, "picture_" + error.code])
        item.reponse, item.state = app_failure("drawing", language), "done"
        return
    except (RuntimeError, ValueError, OSError, PictureJobError) as error:
        item.erreurs.extend([*errors, "picture_" + _code(error)])
        item.reponse, item.state = app_failure("drawing", language), "done"
        return
    item.erreurs.extend(errors)
    item.cout_eur = float(spend.total)
    item.tokens = {"in": spend.tokens_in, "out": spend.tokens_out}
    if spend.models:
        item.provider_model = spend.models[-1]
    item.latence_ms.update({f"picture_{k}": v for k, v in timings.items()})
    # The request's own language, as the rewrite (CPU) or the checklist
    # (painting by code) named it; else the conversation's.
    language = answer_language(
        cpu.language
        if cpu is not None
        else instead[2]
        if instead is not None
        else (ck or {}).get("language"),
        language,
    )
    if cpu is not None and cpu.late:
        item.reponse = app_failure("drawing", language, timeout=True)
        item.state = "done"
        return
    if cpu is not None and (cpu.refused or not candidates):
        # Refused by the rewrite (violence, hate, sexual content) or every
        # picture removed by the content classifier: said, nothing shown.
        item.reponse = text(language, "cpu_refused" if cpu.refused else "cpu_filtered")
        item.state = "done"
        LOGGER.info(
            "picture_cpu_turn refused=%s filtered=%d cost_eur=%s",
            cpu.refused,
            cpu.filtered,
            spend.total,
        )
        return
    if not candidates:
        timed_out = "picture_draft_timeout" in errors
        item.reponse = app_failure("drawing", language, timeout=timed_out)
        item.state = "done"
        return
    await _status("finishing", language)
    urls = [await _store_image(candidate["image"]) for candidate in candidates]
    from services.orchestrator.pictures.bare import image_only

    # One picture asked for, unframed and alone: the suggested candidate is
    # shown by itself, with no numbered board, frame or choice links.
    alone = image_only(request_text)
    if len(candidates) > 1 and not alone:
        try:
            sheet = await run_job(
                "sheet", {"thumbs": [c["thumb"]["data"] for c in candidates]}
            )
            sheet_url = await _store_image(sheet["image"])
        except (PictureJobError, KeyError, TypeError, ValueError) as error:
            item.erreurs.append("picture_sheet_" + _code(error))
            sheet_url = urls[0]
    else:
        sheet_url = urls[0]
    title = (
        (cpu.rewrite.title if cpu is not None and cpu.rewrite is not None else "")
        or title_of(candidates[0]["svg"])
        or DEFAULT_TITLES["drawing"].get(language, DEFAULT_TITLES["drawing"]["en"])
    )
    file_requested = _file_requested(request)
    owner = str(getattr(request, "artifact_owner", "") or "")
    # A CPU picture keeps the server's own picture: a later edit starts from it.
    renders = [
        (
            (await _store_image({"mime": "image/png", "data": c["render"]})).rsplit(
                "/", 1
            )[-1]
            if c.get("render")
            else ""
        )
        for c in candidates
    ]
    picture_set = await asyncio.to_thread(
        store.create,
        owner,
        language,
        title,
        [
            store.Candidate(
                image_key=url.rsplit("/", 1)[-1],
                svg=candidate["svg"],
                measure=candidate.get("measure") or {},
                source=str(candidate.get("source") or ""),
                seed=int(candidate.get("seed") or 0),
                prompt=str(candidate.get("prompt") or ""),
                render_key=render,
                render_hash=str(candidate.get("render_hash") or ""),
                unmet=candidate.get("unmet"),
            )
            for url, candidate, render in zip(urls, candidates, renders)
        ],
    )
    if cpu is not None and cpu.rewrite is not None:
        picture_set.engine = "cpu"
        picture_set.checks = list(cpu.rewrite.checks)
        picture_set.misses = 1 if cpu.unsatisfied else 0
        picture_set.prompt = cpu.rewrite.prompt
        picture_set.seed = picture_set.candidates[0].seed
        picture_set.labels = list(cpu.rewrite.labels)
        picture_set.diagram = cpu.rewrite.diagram
        picture_set.request = request_text
        await asyncio.to_thread(store.update, picture_set)
    footer = ""
    if store_artifact and owner:
        prepared = prepare(Block("svg", candidates[0]["svg"], True), title, language)
        if prepared.problems:
            item.erreurs.append("picture_artifact_invalid")
        else:
            filename = _export_name(request_text, title, picture_extension(picture_set))
            try:
                stored = artifact_store.create(
                    owner,
                    title,
                    filename,
                    prepared.document.encode("utf-8"),
                    item.request_id,
                )
            except ArtifactError as error:
                item.erreurs.append(error.code)
                if error.code == "artifact_quota":
                    footer = app_quota(language, *artifact_store.quota_limits())
            else:
                artifact_id, version = str(stored["id"]), int(stored["version"])
                picture_set.artifact_id = artifact_id
                picture_set.artifact_version = version
                picture_set.file_requested = file_requested
                picture_set.request = request_text
                picture_set.checklist = ck or {}
                picture_set.living = dict(candidates[0].get("living") or {})
                picture_set.current_source = picture_set.candidates[0].source
                picture_set.texts = checklist_texts(ck)
                await asyncio.to_thread(store.update, picture_set)
                await asyncio.to_thread(store.link_artifact, picture_set)
                item.artifacts = [
                    {
                        "id": artifact_id,
                        "version": version,
                        "picture_set": picture_set.set_id,
                    }
                ]
                footer = artifact_footer(
                    artifact_id, version, title, filename, language, temporary=False
                )
                if file_requested:
                    footer = (
                        file_line(artifact_id, version, filename, language)
                        + "\n\n"
                        + footer
                    )
    note = ""
    if cpu is not None and cpu.rewrite is not None:
        from services.orchestrator.pictures import cpu_checks

        note = cpu_checks.outcome(
            language,
            cpu.rewrite.checks,
            [c.get("unmet") for c in candidates],
            cpu.attempts,
            cpu.unsatisfied,
            cpu_checks.gaps_of(candidates),
        )
        if cpu.unsatisfied:
            item.erreurs.append("picture_cpu_unsatisfied")
            if "picture_code_instead_unmet" in errors:
                note += " " + text(language, "code_failed_too")
    elif instead is not None:
        from services.orchestrator.pictures import cpu_checks

        note = text(
            language,
            "code_instead",
            n=instead[1],
            items=cpu_checks.items(language, instead[0]),
        )
        item.erreurs.append("picture_code_instead")
    item.reponse = _answer(
        language,
        request_text,
        picture_set,
        urls,
        sheet_url,
        footer,
        note,
        # Pictures left out because they failed a check are not "could not
        # be made".
        partial=instead is None and (cpu is None or not cpu.selected),
        alone=alone,
    )
    # Server-made references: the answer filter keeps only these image and
    # link targets (source_truth.drawing_references).
    item.images = [{"reference": sheet_url, "kind": "picture"}] + [
        {"reference": reference, "kind": "picture"}
        for reference in picture_links(picture_set, urls)
    ]
    item.state = "done"
    item.latence_ms["picture_ready"] = (time.monotonic() - started) * 1000
    LOGGER.info(
        "picture_turn engine=%s candidates=%d cost_eur=%s seconds=%.1f"
        " render_seconds=%s",
        picture_set.engine,
        len(candidates),
        spend.total,
        time.monotonic() - started,
        [c.get("render_seconds") for c in candidates] if cpu is not None else "",
    )
