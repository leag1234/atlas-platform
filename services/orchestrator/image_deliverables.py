"""Image files a Work turn delivers as files of their own.

Owner decision (2026-12-27): Atlas draws pictures (make_pictures, the chat's
picture turns) and builds images with code (a chart, a poster, a comic strip
composed by a script), yet in Work those images only reached the person inside
a document or deck, or through the end of the turn saving every new workspace
file. A request for "the finished poster as a downloadable PNG" had no
delivery path of its own, and a turn that stopped delivered nothing.

An image is published like any deliverable (project_document_tools.
publish_image: the same publication, refusal budget and receipts), with the
checks that make sense for a picture:

- code reads it: Pillow opens and fully decodes it, and the format it holds
  is the one its name says (a JPEG named .png is refused by name, with the
  suffix it needs); its size is bounded;
- code measures it: width, height, orientation, aspect ratio, frames, and
  whether it holds a single flat colour (a blank render: nothing drawn, a
  gap code is sure of);
- the check against the request is the deliverable check's own model call
  (deliverable_check: same rules, same budget, at most one refusal a turn),
  given the measured facts and the picture itself scaled down, as a document
  gives its first page (vision; never in strict privacy, where the picture
  stays with the owned models and the file is published unverified).
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_FLOOR, Decimal
from fractions import Fraction
import io
import json
import logging
import time
from typing import Any

from packages.picture_copy import MAX_PIXELS

# The image formats a deliverable may have, by suffix, as Pillow names them.
IMAGE_FORMATS = {
    ".png": "PNG",
    ".jpg": "JPEG",
    ".jpeg": "JPEG",
    ".webp": "WEBP",
    ".gif": "GIF",
}
SUFFIX_OF = {"PNG": ".png", "JPEG": ".jpg", "WEBP": ".webp", "GIF": ".gif"}
MAX_BYTES = 16 * 1024 * 1024
# The picture the check reads: as the documents' first page, small.
CHECK_SIDE = 768
# An aspect ratio is said with terms up to this (2:3, 16:9, 4:5).
RATIO_TERMS = 32


class ImageError(ValueError):
    """An image that cannot be delivered, with what to do."""


class WrongFormat(ImageError):
    """A readable image of another format than its name says."""


INVALID = (
    "invalid_image: {name} is not a readable {format} image (corrupt, "
    "truncated, empty or another kind of file). Save it again with an image "
    "library (for example Pillow: image.save(path)), open it once to be sure, "
    "and publish it again."
)
MISMATCH = (
    "image_format_mismatch: {name} holds a {real} image, not a {expected} one. "
    "Publish it under a path ending in {suffix}, or convert it to {expected} "
    "first (for example Pillow: Image.open(src).save(path))."
)
TOO_LARGE = (
    "image_size_limit: {name} is {size}; an image deliverable is at most "
    "16 MB and 50 million pixels. Save it smaller and publish it again."
)
FLAT = (
    "the image is one flat colour over all its {width}x{height} pixels: "
    "nothing is drawn on it"
)
UNSUPPORTED = "unsupported_image_format: {suffix} is not an image format Atlas delivers"


@dataclass(frozen=True)
class ImageFacts:
    format: str
    width: int
    height: int
    frames: int
    flat: bool

    def measured(self) -> dict[str, Any]:
        """The facts the check and the answer may state."""
        orientation = (
            "portrait (vertical)"
            if self.height > self.width
            else "landscape (horizontal)"
            if self.width > self.height
            else "square"
        )
        facts: dict[str, Any] = dict(
            format=f"{self.format} image file",
            width_pixels=self.width,
            height_pixels=self.height,
            orientation=orientation,
            aspect_ratio=ratio(self.width, self.height) + " (width:height)",
        )
        if self.frames > 1:
            facts["frames"] = self.frames
        return facts


def ratio(width: int, height: int) -> str:
    """The aspect ratio in small terms (1024x1536 is 2:3), approximate when
    the exact one has large terms."""
    value = Fraction(width, height).limit_denominator(RATIO_TERMS)
    return f"{value.numerator}:{value.denominator}"


def inspect(raw: bytes, suffix: str, name: str) -> ImageFacts:
    """Read an image as the person will open it; a named ImageError otherwise."""
    from PIL import Image

    expected = IMAGE_FORMATS.get(suffix.lower())
    if expected is None:
        raise ImageError(UNSUPPORTED.format(suffix=suffix))
    if len(raw) > MAX_BYTES:
        raise ImageError(
            TOO_LARGE.format(name=name, size=f"{len(raw) / 1048576:.1f} MB")
        )
    try:
        with Image.open(io.BytesIO(raw)) as image:
            real = str(image.format or "")
            width, height = image.size
            if width * height > MAX_PIXELS:
                raise ImageError(
                    TOO_LARGE.format(name=name, size=f"{width}x{height} pixels")
                )
            image.verify()
        # verify() leaves the image unusable: decoded again, completely.
        with Image.open(io.BytesIO(raw)) as image:
            image.load()
            frames = int(getattr(image, "n_frames", 1) or 1)
            # One colour over every pixel, transparency included: blank.
            flat = image.convert("RGBA").getcolors(1) is not None
    except ImageError:
        raise
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
        raise ImageError(INVALID.format(name=name, format=expected)) from None
    if real != expected:
        raise WrongFormat(
            MISMATCH.format(
                name=name,
                real=real or "different",
                expected=expected,
                suffix=SUFFIX_OF.get(real, "its own format's suffix"),
            )
        )
    return ImageFacts(expected, width, height, frames, flat)


def converted(raw: bytes, suffix: str) -> bytes:
    """A picture's bytes in the format of suffix (unchanged when already so)."""
    from PIL import Image

    target = IMAGE_FORMATS[suffix.lower()]
    with Image.open(io.BytesIO(raw)) as image:
        if image.format == target:
            return raw
        picture = image.convert("RGB" if target == "JPEG" else "RGBA")
        output = io.BytesIO()
        options: dict[str, Any] = {"quality": 92} if target in {"JPEG", "WEBP"} else {}
        picture.save(output, target, **options)
        return output.getvalue()


def check_picture(raw: bytes) -> bytes:
    """The picture the check reads: PNG, at most CHECK_SIDE on a side."""
    from PIL import Image

    with Image.open(io.BytesIO(raw)) as image:
        picture = image.convert("RGB")
        picture.thumbnail((CHECK_SIDE, CHECK_SIDE))
        output = io.BytesIO()
        picture.save(output, "PNG", optimize=True)
        return output.getvalue()


def certain_gaps(facts: ImageFacts) -> list[str]:
    """What code is sure the image lacks."""
    return [FLAT.format(width=facts.width, height=facts.height)] if facts.flat else []


async def review(
    tools: Any,
    facts: ImageFacts,
    raw: bytes,
    seconds: float,
    *,
    complete: Any = None,
) -> Any:
    """Check an image against the request; never raises.

    deliverable_check.review's call, with the measured facts and the picture
    itself in place of a document's text and first page. Returns its Outcome,
    to decide on (deliverable_check.decide: one refusal a turn, then the
    measured gaps are said).
    """
    from services.orchestrator import deliverable_check as check
    from services.orchestrator import examiner_turn
    from services.orchestrator.work_pictures import plan_profiles

    if examiner_turn.governs():
        # The examiner looks at the delivered image (examiner_govern.py).
        return check.Outcome()
    seconds = min(check.CHECK_SECONDS, seconds)
    started = time.monotonic()
    outcome = check.Outcome()
    outcome.certain = certain_gaps(facts)
    model = getattr(tools, "check_model", None)
    request = getattr(tools, "request_text", "")
    count = getattr(tools, "deliverable_checks", 0)
    count = count if isinstance(count, int) else check.MAX_CHECKS
    profile = getattr(model, "profile", None) if model is not None else None
    strict = bool(getattr(model, "strict", False))
    allowance = Decimal(check.CHECK_BUDGET_EUR)
    left_allowance = getattr(model, "allowance", None)
    if isinstance(left_allowance, Decimal):
        allowance = min(allowance, left_allowance)
    if (
        not check.enabled()
        or not isinstance(request, str)
        or not request.strip()
        or not isinstance(profile, str)
        or strict
        or count >= check.MAX_CHECKS
        or seconds < check.MIN_SECONDS
        or allowance <= 0
    ):
        outcome.gaps = list(outcome.certain)
        outcome.measured = list(outcome.certain)
        return outcome
    tools.deliverable_checks = count + 1
    try:
        picture = check_picture(raw)
    except Exception:  # noqa: BLE001 - inspect() read it: never expected
        outcome.gaps = list(outcome.certain)
        outcome.measured = list(outcome.certain)
        return outcome
    measured = facts.measured()
    measured["picture"] = (
        "the attached picture is the whole image file, scaled down; words "
        "drawn in the image are read on the picture"
    )
    earlier = [
        str(text)
        for text in (getattr(tools, "earlier_requests", None) or [])[
            -check.EARLIER_MESSAGES :
        ]
        if isinstance(text, str) and text.strip()
    ]
    body = check.messages(request, earlier, measured, "", picture)
    call = complete or check._complete
    found: list[str] | None = None
    cost = Decimal(0)
    for name_of_profile, limit in plan_profiles(tools) or [(profile, seconds)]:
        left = seconds - (time.monotonic() - started)
        if left < check.MIN_SECONDS:
            break
        payload: dict[str, Any] = {
            "messages": body,
            "tools": [],
            "response_format": {"type": "json_object"},
            "profile": name_of_profile,
            "max_tokens": check.CHECK_TOKENS,
            "timeout": min(limit, left),
            "budget_eur": str(
                allowance.quantize(Decimal("0.0001"), rounding=ROUND_FLOOR)
            ),
            "reasoning_effort": "none",
            "reasoning_disabled": True,
            "sampling_temperature": 0.0,
            "single_attempt": True,
            "local_enabled": False,
        }
        try:
            reply = await call(payload, min(limit, left) + 5)
        except Exception as error:  # noqa: BLE001 - never blocks the delivery
            logging.getLogger(__name__).warning(
                json.dumps(
                    {"event": "image_check_failed", "error": type(error).__name__}
                )
            )
            continue
        try:
            spent = Decimal(str(reply.get("cost_eur") or 0))
        except ArithmeticError:
            spent = Decimal(0)
        if spent.is_finite() and spent > 0:
            cost += spent
            if model is not None and isinstance(getattr(model, "spent", None), Decimal):
                model.spent += spent
        found = check.gaps_of(str(reply.get("text") or ""))
        if found is not None:
            break
    outcome.cost_eur = cost
    outcome.seconds = time.monotonic() - started
    outcome.image = True
    if found is None:
        outcome.gaps = list(outcome.certain)
        outcome.measured = list(outcome.certain)
        return outcome
    outcome.checked = True
    outcome.gaps = outcome.certain + found
    outcome.measured = list(outcome.certain)
    logging.getLogger(__name__).warning(
        json.dumps(
            {
                "event": "image_check",
                "format": facts.format,
                "gaps": len(found),
                "certain": len(outcome.certain),
                "seconds": round(outcome.seconds, 2),
                "cost_eur": str(cost),
            }
        )
    )
    return outcome
