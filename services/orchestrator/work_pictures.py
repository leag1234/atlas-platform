"""Pictures drawn inside a Work turn, for a document that shows them.

Owner correction (2026-11-16): a picture book asked as "one picture per word"
is not a list of emoji (there is none for a radish or a tree house). Atlas
understands what the request needs, plans the steps (the pictures first, then
the document that holds them), does them and checks the result. The same
holds for a menu with a photo of each dish or slides presenting five animals.

make_pictures draws one picture per item on the CPU picture server (the open
image model behind the chat's pictures, infra/pictures-cpu), checks each one
against its item through the vision role (pictures/cpu_checks.py, the check of
the chat's pictures), redraws a picture that does not show its item once when
time allows, and keeps the pictures under references that publish_document
places in the document (picture-<12 hex>). A reference resolves only to a
picture of the same conversation: never a path.

Time: the server draws one picture at a time, about 23 s each (its health
measures it), so twelve pictures take about five minutes. The tool states the
estimate when it starts, draws what fits in the turn's time (a closing reserve
is kept for the document and the answer) and names the items left with the time
they need; the answer says so and offers to go on. Pictures already drawn for
the same item in this conversation are reused: going on draws only the rest.
"""

from __future__ import annotations

import asyncio
import base64
from decimal import Decimal
from fractions import Fraction
import hashlib
import io
import json
import logging
import os
from pathlib import Path
import re
import time
from typing import Annotated, Any, Literal
import unicodedata

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field

NAME = "make_pictures"
REFERENCE = re.compile(r"picture-[0-9a-f]{12}")
# The turn keeps this much time after the pictures: the document, its check
# and the closing answer.
CLOSING_RESERVE_SECONDS = 75.0
# Pictures drawn before the agent writes leave this for writing the document,
# publishing and checking it (the turn's closing is kept apart).
WRITING_RESERVE_SECONDS = 75.0
# Per picture, beyond the server's own drawing time: transfer and the check.
CHECK_SECONDS = 2.0
# The vision check of all the pictures of a call, at most.
CHECK_BUDGET_EUR = Decimal("0.05")
# The longest a call may take (the loop gives this tool more than others).
TOOL_SECONDS = 900.0
RETENTION_SECONDS = 30 * 86400
# Pictures enter documents as JPEG at this size: a page shows them at most
# 320 points high; 12 pictures stay well under the 16 MB file limit.
SIDE = 768
QUALITY = 85

DESCRIPTION = (
    "Draw pictures with the open image model, one per item, and keep them for "
    "this conversation. Use it whenever the person wants pictures, "
    "illustrations, drawings or photos of things: in a file (a picture book, a "
    "menu with each dish, slides presenting animals, a catalogue) or as image "
    "files of their own (a poster, an illustration, the panels of a comic). "
    "Emoji and symbols are not pictures: use them only when the person asks for "
    "emoji. The fields are items (1 to 16, each with label, description, "
    "optional text and optional shape) and optional style; nothing else. Give each item a "
    "short label (the word or name as the document shows it) and a "
    "description of the scene alone, in English like the style: the subjects, what they do, the "
    "setting, the colours. The image model draws false letters as soon as it "
    "hears of writing, so neither description nor style ever holds or mentions "
    "words, a title, a date, typography, or the printed thing the picture is for "
    "(poster, cover, label). Words the person wants on the picture go in text, "
    "one entry per line exactly as they wrote it, each with its size: code sets "
    "them over a calm part of the scene, correctly spelled, and keeps the "
    "drawing without them, so that asking for the same item with other words or "
    "sizes only sets the words again. "
    "Give the common look (style) once. Give the shape the picture must fill, "
    "width:height, between 1:2 and 2:1 (2:3 for an upright poster, 16:9 for a "
    "wide scene; square without it): a picture drawn in its final shape needs "
    "no margins and no crop. Something longer than that is composed of several "
    "pictures. Inside a document, titles, "
    "dates and names go in the document's text, not in text. The tool returns a reference per "
    "picture drawn: place each one in its section of publish_document as a "
    "Markdown line ![label](reference); or deliver it as an image file with "
    "publish_document, path name.png (or .jpg, .webp) and the reference as "
    "content. Each picture is also saved in the workspace (workspace_path) for "
    "a command to compose (several panels in one strip, a layout of your own), "
    "the result then published by its path. Pictures take about "
    "25 seconds each: the tool draws what fits in the time of this turn and "
    "names the items left with the time they need; deliver the document with "
    "the pictures drawn, say which are missing and offer to continue. Calling "
    "it again in this conversation with the same items reuses the pictures "
    "already drawn and draws only the rest."
)


def fitting(limit: int) -> BeforeValidator:
    """A text of the drawing longer than limit, cut at a word: a writer does
    not count characters, and a rich description was refused with every other
    item of the call, several times in a row. What comes last in it is the
    detail; the check of the picture reads the same text."""

    def cut(value: object) -> object:
        if not isinstance(value, str) or len(value) <= limit:
            return value
        return value[: limit + 1].rsplit(None, 1)[0][:limit]

    return BeforeValidator(cut)


def proportions(value: object) -> object:
    """A shape as writers give it ("2:3", "2x3", "1000 x 1500"), as "2:3"."""
    if not isinstance(value, str) or not value.strip():
        return value or ""
    found = [Fraction(side) for side in re.findall(r"\d+(?:\.\d+)?", value)]
    if len(found) != 2 or not all(0 < side < 10**5 for side in found):
        return value
    ratio = found[0] / found[1]
    return f"{ratio.numerator}:{ratio.denominator}"


def sides(shape: str) -> tuple[int, int]:
    width, height = shape.split(":")
    return int(width), int(height)


# The size of a line of words, as a share of the largest.
SIZES = {"large": 1.0, "medium": 0.65, "small": 0.45}


class Line(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    words: str = Field(min_length=1, max_length=120)
    size: Literal["large", "medium", "small"] = "large"


def as_lines(value: object) -> object:
    """The lines of words as writers give them: one text, or a list of texts."""
    if value is None:
        return []
    if isinstance(value, str):
        value = value.splitlines()
    if not isinstance(value, list):
        return value
    lines = [{"words": x.strip()} if isinstance(x, str) else x for x in value]
    return [line for line in lines if line != {"words": ""}]


class Item(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    label: str = Field(min_length=1, max_length=120)
    description: Annotated[str, fitting(600)] = Field(min_length=1, max_length=600)
    # Words to show on the picture, only when the person asks for them: set by
    # code on a scene drawn without any writing.
    text: Annotated[list[Line], BeforeValidator(as_lines)] = Field(
        default_factory=list, max_length=6
    )
    shape: Annotated[str, BeforeValidator(proportions)] = Field(
        default="", pattern=r"^([1-9]\d*:[1-9]\d*)?$", max_length=20
    )


# The image model letters badly: a poster's bicycle came with garbled
# pseudo-words baked in (staging -91). So it never writes: the scene is drawn
# without any writing, and words the person asked for are set by code.
NO_LETTERING = (
    " The picture contains no text: no letters, numbers, words, signs, labels "
    "or captions anywhere."
)
# Said of a scene that will carry words: measured on eight posters, none came
# with false letters, and the calm part is the scene's own sky or wall. Told of
# a poster and its title, then forbidden to write, the model still wrote on four
# of five.
ROOM = (
    " The upper third of the picture is open calm background that belongs to "
    "the scene (sky, wall, water or night), with nothing in it. Wordless "
    "picture, plain blank surfaces."
)
# Said in the redraw of a picture whose check found writing in it. A subject
# that carries print by nature (a page, a book, a card, a screen, a sign, a
# package) came with pseudo-words twice in a row and was left out: a sheet
# asked with two pictures had one, turn after turn (staging -184 to -187).
BLANK_SURFACES = (
    " Every surface in the picture (paper, pages, cards, screens, signs, "
    "packages, fabric) is plain and blank, without any print or marks."
)
# Draws of one picture at most: a picture that misses its item is drawn once
# more; one with writing in it, while the turn's time allows, twice more, from
# its scene said again without any mention of writing (scene_alone).
ATTEMPTS = 2
LETTERING_ATTEMPTS = 3


# The check of a picture that must hold no writing states the presence of
# writing, never its absence. The vision check answers true only when a
# statement is clearly shown and false when it cannot tell: asked "the picture
# holds no writing", every doubtful close-up (stitches, edges, grain, folds)
# came back false, was read as writing, and the picture was left out after its
# redraws: a sheet asked with two pictures kept one, in every version (staging
# -184 to -189). Asked "the picture shows letters, words or numbers", a doubt
# is false and the picture stays.
WRITING_SHOWN = (
    "The picture clearly contains letters, numbers or words, readable or not "
    "(lines, edges, stitches, folds, grain and patterns are not writing)"
)


SCENE = (
    "You receive the description and the style given to an image model for one "
    "picture. The model drew false letters because they mention writing or a "
    "printed thing. Say the same picture again as a scene alone, in English: "
    "keep every subject, action, position, colour and setting; leave out every "
    "word to write, title, date, name, typography, and the printed thing it is "
    "for (poster, cover, label, card). Reply with JSON only: "
    '{"description": "...", "style": "..."}'
)


class Scene(BaseModel):
    model_config = ConfigDict(extra="ignore")

    description: Annotated[str, fitting(600)] = Field(min_length=1)
    style: Annotated[str, fitting(300)] = ""


def parse_scene(reply: str) -> Scene | None:
    from packages.model_json import object_content

    try:
        return Scene.model_validate(object_content(reply))
    except ValueError:
        return None


async def scene_alone(
    tools: Any, item: Item, style: str, call: Any = None
) -> Scene | None:
    """The picture's description and style without any mention of writing."""
    messages = [
        {"role": "system", "content": SCENE},
        {
            "role": "user",
            "content": json.dumps(
                {"description": item.description, "style": style}, ensure_ascii=False
            ),
        },
    ]
    found = await ask(tools, messages, 500, "picture_scene", call, parse_scene)
    return found if isinstance(found, Scene) else None


def words_of(item: Item) -> list[dict[str, str]]:
    return [{"words": line.words, "size": line.size} for line in item.text]


async def words_set(image: str, text: list[Line]) -> str | None:
    """The picture (base64 PNG) with its words set by code; None if it failed,
    or if the font lacks one of their characters."""
    from services.orchestrator.pictures.worker import PictureJobError, run_job

    try:
        done = await run_job(
            "cpu_finish",
            {
                "image": image,
                "text": [line.words for line in text],
                "scales": [SIZES[line.size] for line in text],
            },
        )
        placed = done["report"]["text"]
        if placed.get("missing") or not placed.get("lines"):
            return None
        return str(done["image"]["data"])
    except (PictureJobError, KeyError, TypeError, AttributeError):
        return None


class MakePictures(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    items: list[Item] = Field(min_length=1, max_length=16)
    style: Annotated[str, fitting(300)] = Field(default="", max_length=300)


# What a refused call is told: the whole expected shape, with its limits.
EXPECTED = (
    "make_pictures takes exactly these fields: items, a list of 1 to 16 "
    "objects, each with label (1 to 120 characters: the item as the file or "
    "caption names it), description (1 to 600 characters, in English: what the "
    "scene shows, without any mention of writing), optional text (at most 6 "
    'lines, each {"words": "...", "size": "large", "medium" or "small"}: the '
    "words code sets on the picture, only when the person asks for them) and optional "
    "shape (width:height, such as 2:3); and optional "
    "style (at most 300 characters: the shared look). No other field, at the "
    "top or in an item: a layout, a size in pixels or a file name belongs to "
    "the file that shows the pictures (publish_document, or a command that "
    "composes them)."
)


def arguments_of(arguments: str) -> MakePictures:
    """The call's arguments, or a refusal stating the expected schema.

    A standalone comic asked with extra keys (panels, layout, aspect ratio)
    came back with pydantic's six raw errors and the turn stopped (production
    383): the refusal names what is wrong and the whole expected shape."""
    from pydantic import ValidationError

    from services.orchestrator.project_document_input import explain

    try:
        value = json.loads(arguments)
    except ValueError:
        raise ValueError(
            "invalid_arguments: the arguments are not JSON. " + EXPECTED
        ) from None
    try:
        return MakePictures.model_validate(value)
    except ValidationError as error:
        found = explain(error, MakePictures).removeprefix(
            "Invalid document arguments. "
        )
        raise ValueError(
            "invalid_arguments: "
            + found.removesuffix(" Correct these fields and call the tool again.")
            + " "
            + EXPECTED
        ) from None


def enabled() -> bool:
    """Offered only where the CPU picture server is configured."""
    from services.orchestrator.pictures import cpu_server

    return cpu_server.configured()


def declaration() -> dict[str, object]:
    return {
        "type": "function",
        "function": {
            "name": NAME,
            "description": DESCRIPTION,
            "parameters": MakePictures.model_json_schema(),
        },
    }


def directory() -> Path:
    """ATLAS_WORK_PICTURE_DIR, else the instance's data directory: under the
    deployed tree's BRAIN/ the pictures of a conversation were lost at every
    deployment, and a follow-up after one redrew them all."""
    configured = os.environ.get("ATLAS_WORK_PICTURE_DIR", "").strip()
    if configured:
        return Path(configured)
    return Path(os.environ.get("ATLAS_DATA_DIR", "BRAIN")) / "work-pictures"


def conversation_dir(tools: Any) -> Path | None:
    """This conversation's pictures; None when the turn has no conversation."""
    key = getattr(tools, "picture_scope", None)
    if not isinstance(key, str) or not key:
        return None
    return directory() / hashlib.sha256(key.encode()).hexdigest()[:32]


def normal(label: str) -> str:
    """A label as items are matched: case, accents, punctuation and spacing
    set aside ("Moulin À vent !" and "moulin a vent")."""
    letters = unicodedata.normalize("NFKD", label.casefold())
    kept = "".join(
        " " if unicodedata.category(c)[0] in {"P", "S", "Z"} else c
        for c in letters
        if not unicodedata.combining(c)
    )
    return " ".join(kept.split())


def _item_key(item: Item, style: str) -> str:
    """One picture per item of a conversation: its label, whatever the words
    of its description (a follow-up plans the same items in other words and
    must reuse what was drawn, staging 2026-11-16)."""
    return hashlib.sha256(normal(item.label).encode()).hexdigest()


def _same_item(label: str, other: str) -> bool:
    """Two labels of one item: the words of one are all among the other's.

    A follow-up plans the items of the same file in other words ("close-up of
    the folded sheet with holes" for "folded sheet with holes"). Matched by
    exact label only, the picture drawn before was drawn again, and the earlier
    one was placed too: three pictures where two were asked (staging -184).
    """
    words, others = set(normal(label).split()), set(normal(other).split())
    return bool(words and others) and (words <= others or others <= words)


def _earlier_pictures(
    items: list[Item], index: dict[str, dict[str, Any]], folder: Path
) -> dict[int, dict[str, Any]]:
    """Position of an item -> the picture this conversation drew for it.

    The same label first; then a label in other words (_same_item), when it
    pairs one item with one earlier picture only: an item that could be two
    earlier pictures, or a picture two items could take, is drawn anew.
    """

    def drawn(entry: object) -> bool:
        return (
            isinstance(entry, dict)
            and (folder / (str(entry.get("reference")) + ".jpg")).is_file()
        )

    def fills(entry: dict[str, Any], item: Item) -> bool:
        """Another shape asked is another picture; a follow-up that does not
        say the shape again takes the picture as it is."""
        return item.shape in ("", entry.get("shape", ""))

    found: dict[int, dict[str, Any]] = {}
    taken: set[str] = set()
    for position, item in enumerate(items):
        key = _item_key(item, "")
        if key in index and drawn(index[key]) and fills(index[key], item):
            found[position] = index[key]
            taken.add(key)
    candidates: dict[int, list[str]] = {}
    for position, item in enumerate(items):
        if position in found:
            continue
        candidates[position] = [
            key
            for key, entry in index.items()
            if key not in taken
            and drawn(entry)
            and fills(entry, item)
            and _same_item(item.label, str(entry.get("label", "")))
        ]
    for position, keys in candidates.items():
        if len(keys) != 1:
            continue
        if sum(keys[0] in other for other in candidates.values()) != 1:
            continue
        found[position] = index[keys[0]]
    return found


def _index(folder: Path) -> dict[str, dict[str, Any]]:
    try:
        value = json.loads((folder / "index.json").read_text())
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _purge(root: Path, now: float) -> None:
    """Drop conversation folders not written to for the retention time."""
    try:
        folders = list(root.iterdir())
    except OSError:
        return
    for folder in folders:
        try:
            if folder.is_dir() and now - folder.stat().st_mtime > RETENTION_SECONDS:
                for child in folder.iterdir():
                    child.unlink()
                folder.rmdir()
        except OSError:
            continue


# The drawing without its words, next to the picture that carries them.
SCENE_SUFFIX = "-scene.png"


async def reworded(
    folder: Path, key: str, item: Item, entry: dict[str, Any]
) -> dict[str, Any] | None:
    """The picture drawn earlier with the words now asked, set again on its
    drawing; None when that drawing cannot carry them (it is drawn anew)."""
    reference = str(entry.get("reference"))
    # A picture drawn without words is its own drawing.
    path = folder / (reference + (SCENE_SUFFIX if entry.get("text") else ".png"))
    if path.is_symlink() or not path.is_file():
        return None
    scene = path.read_bytes()
    done = await words_set(base64.b64encode(scene).decode("ascii"), item.text)
    if done is None:
        return None
    png, checked = _png(done), str(entry.get("checked", "unchecked"))
    shape = item.shape or str(entry.get("shape", ""))
    saved = await asyncio.to_thread(
        _save,
        folder,
        key,
        item.label,
        _jpeg(done),
        checked,
        png,
        shape,
        words_of(item),
        scene,
    )
    return dict(
        label=item.label,
        reference=saved,
        checked=checked,
        reused=True,
        writing="set by code",
        size=measured(png),
    )


def _save(
    folder: Path,
    key: str,
    label: str,
    jpeg: bytes,
    checked: str,
    original: bytes = b"",
    shape: str = "",
    text: list[dict[str, str]] | None = None,
    scene: bytes = b"",
) -> str:
    """Keep a picture: the JPEG documents place, the PNG (original) an image
    file delivers at its full size, and, when words were set on it, the drawing
    without them (scene)."""
    root = folder.parent
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    folder.mkdir(exist_ok=True, mode=0o700)
    reference = "picture-" + os.urandom(6).hex()
    kept = [(".jpg", jpeg)] + ([(".png", original)] if original else [])
    kept += [(SCENE_SUFFIX, scene)] if scene else []
    for suffix, raw in kept:
        with (folder / (reference + suffix)).open("xb") as output:
            os.fchmod(output.fileno(), 0o600)
            output.write(raw)
    index = _index(folder)
    index[key] = {
        "reference": reference,
        "label": label,
        "checked": checked,
        "shape": shape,
        **({"text": text} if text else {}),
    }
    staged = folder / "index.json.tmp"
    staged.write_text(json.dumps(index))
    staged.chmod(0o600)
    staged.replace(folder / "index.json")
    return reference


def resolve(tools: Any, reference: str) -> bytes:
    """The JPEG of a picture of this conversation, or a named refusal."""
    folder = conversation_dir(tools)
    if folder is None or not REFERENCE.fullmatch(reference):
        raise ValueError(f"unknown_picture_reference: {reference[:40]}")
    path = folder / (reference + ".jpg")
    if path.is_symlink() or not path.is_file():
        raise ValueError(
            f"unknown_picture_reference: {reference[:40]} is not a picture drawn "
            "by make_pictures in this conversation"
        )
    return path.read_bytes()


def original(tools: Any, reference: str) -> bytes:
    """A picture of this conversation at the size it was drawn (PNG), else
    the JPEG documents place (pictures kept before originals were)."""
    jpeg = resolve(tools, reference)
    folder = conversation_dir(tools)
    path = folder / (reference + ".png") if folder is not None else None
    if path is not None and path.is_file() and not path.is_symlink():
        return path.read_bytes()
    return jpeg


# Where the pictures of a call are saved in the workspace.
WORKSPACE_FOLDER = "pictures"
WORKSPACE_SECONDS = 20.0


async def workspace_copies(
    tools: Any, pictures: list[dict[str, Any]], end: float
) -> None:
    """Save each picture in the workspace (pictures/<reference>.png) and name
    the path in its result: a command composes them (panels into one strip, a
    title set on a poster), and the image built is published by its path.
    Without a workspace writer, or out of time, the references still serve."""
    workspace = getattr(tools, "workspace", None)
    write = getattr(workspace, "write_bytes", None)
    if not callable(write):
        return
    from services.orchestrator.image_deliverables import converted

    for picture in pictures:
        left = end - time.monotonic()
        if left < 2:
            return
        reference = str(picture.get("reference", ""))
        path = f"{WORKSPACE_FOLDER}/{reference}.png"
        try:
            raw = await asyncio.to_thread(converted, original(tools, reference), ".png")
            await write(path, raw, min(WORKSPACE_SECONDS, left))
        except Exception as error:  # noqa: BLE001 - the reference still serves
            logging.getLogger(__name__).warning(
                json.dumps(
                    {"event": "picture_copy_failed", "error": type(error).__name__}
                )
            )
            continue
        picture["workspace_path"] = path
        copies = getattr(tools, "picture_copies", None)
        if not isinstance(copies, set):
            copies = set()
            try:
                tools.picture_copies = copies
            except AttributeError:
                continue
        copies.add(path)


def described(tools: Any) -> dict[str, dict[str, str]]:
    """reference -> {label, check}, for the pictures of this conversation."""
    folder = conversation_dir(tools)
    if folder is None:
        return {}
    return {
        str(entry.get("reference")): {
            "label": str(entry.get("label")),
            "check": str(entry.get("checked", "unchecked")),
        }
        for entry in _index(folder).values()
        if isinstance(entry, dict)
    }


def _jpeg(png_base64: str) -> bytes:
    from PIL import Image

    with Image.open(io.BytesIO(base64.b64decode(png_base64, validate=True))) as image:
        picture = image.convert("RGB")
        picture.thumbnail((SIDE, SIDE))
        output = io.BytesIO()
        picture.save(output, "JPEG", quality=QUALITY, optimize=True)
        return output.getvalue()


def measured(png: bytes) -> str:
    """The size of a drawn picture, as its file has it; empty if unreadable."""
    from PIL import Image

    try:
        with Image.open(io.BytesIO(png)) as image:
            return f"{image.width}x{image.height}"
    except (OSError, ValueError):
        return ""


def _png(png_base64: str) -> bytes:
    """The drawn picture as PNG bytes; empty when it is not a readable image."""
    from PIL import Image

    try:
        raw = base64.b64decode(png_base64, validate=True)
        with Image.open(io.BytesIO(raw)) as image:
            if image.format == "PNG":
                return raw
            output = io.BytesIO()
            image.save(output, "PNG")
            return output.getvalue()
    except (OSError, ValueError):
        return b""


STATUS = {
    "fr": "Dessin des images : {done}/{total} (encore environ {minutes} min)",
    "en": "Drawing the pictures: {done}/{total} (about {minutes} min left)",
    "de": "Bilder werden gezeichnet: {done}/{total} (noch etwa {minutes} Min.)",
    "es": "Dibujando las imágenes: {done}/{total} (quedan unos {minutes} min)",
    "it": "Disegno delle immagini: {done}/{total} (ancora circa {minutes} min)",
}


# Said when the drawing starts and the turn cannot hold every picture.
PARTIAL = {
    "fr": "Dessin de {fit} images sur {total} dans ce tour (environ {minutes} min) ; les autres ensuite",
    "en": "Drawing {fit} of {total} pictures in this turn (about {minutes} min); the rest afterwards",
    "de": "{fit} von {total} Bildern in diesem Durchgang (etwa {minutes} Min.); der Rest danach",
    "es": "Dibujando {fit} de {total} imágenes en este turno (unos {minutes} min); el resto después",
    "it": "Disegno di {fit} immagini su {total} in questo turno (circa {minutes} min); le altre dopo",
}


async def _status(
    tools: Any, done: int, total: int, seconds: float, fit: int | None = None
) -> None:
    sink = getattr(tools, "sink", None)
    if sink is None:
        return
    language = getattr(tools, "lang", "en")
    table = PARTIAL if fit is not None and fit < total else STATUS
    template = table.get(language if isinstance(language, str) else "en", table["en"])
    try:
        await sink(
            {
                "phase": "artifact_progress",
                "description": template.format(
                    done=done,
                    total=total,
                    fit=fit,
                    minutes=max(1, round(seconds / 60)),
                ),
            }
        )
    except Exception:  # noqa: BLE001 - a status line never stops the drawing
        return


def _deadline(tools: Any, timeout: float, started: float) -> float:
    end = started + timeout
    model = getattr(tools, "check_model", None)
    turn_end = getattr(model, "progress_deadline", None)
    if isinstance(turn_end, (int, float)):
        end = min(end, float(turn_end) - CLOSING_RESERVE_SECONDS)
    return end


async def execute(
    tools: Any,
    arguments: str,
    timeout: float,
    *,
    server: Any = None,
    call: Any = None,
    copies: bool = True,
) -> dict[str, Any]:
    """Draw, check and keep the pictures; server and call are injectable;
    copies saves them in the workspace too (workspace_copies)."""
    from services.orchestrator.pictures import cpu_checks
    from services.orchestrator.pictures import cpu_server as default_server
    from services.orchestrator.pictures.cpu_turn import shown
    from services.orchestrator.pictures.turn import Spend, _gateway

    if getattr(tools, "pictures_prepared", False) is True:
        raise ValueError(
            "pictures_already_planned: the pictures of this file were planned and "
            "drawn before you started (their references are in your instructions). "
            "Publish the file now with them; the answer names the pictures still "
            "missing and offers to continue."
        )
    server = server or default_server
    call = call or _gateway
    started = time.monotonic()
    request = arguments_of(arguments)
    folder = conversation_dir(tools)
    if folder is None:
        raise ValueError("pictures_unavailable: this turn has no conversation")
    _purge(folder.parent, time.time())
    index = _index(folder)
    style = " ".join(request.style.split())
    results: list[dict[str, Any]] = []
    todo: list[tuple[int, Item, str]] = []
    earlier = _earlier_pictures(list(request.items), index, folder)
    for position, item in enumerate(request.items):
        key = _item_key(item, style)
        known: dict[str, Any] | None = earlier.get(position)
        if known is not None and item.text and known.get("text") != words_of(item):
            again = await reworded(folder, key, item, known)
            if again is not None:
                results.append(again)
                continue
            known = None
        if known is not None:
            results.append(
                dict(
                    label=item.label,
                    reference=known["reference"],
                    checked=known.get("checked", "unchecked"),
                    reused=True,
                )
            )
        else:
            results.append(dict(label=item.label))
            todo.append((position, item, key))
    try:
        status = await server.health()
    except Exception as error:  # noqa: BLE001 - said as unavailable
        if todo:
            raise ValueError(
                "picture_engine_unavailable: the picture server does not answer "
                f"({getattr(error, 'code', type(error).__name__)}); no picture "
                "was drawn. Say so plainly; do not replace pictures with emoji "
                "unless the person asked for emoji."
            ) from None
        status = {}
    per = server.expected_wait(status, 1) if todo else 0.0
    per_picture = (
        float(status.get("seconds_per_image"))
        if isinstance(status.get("seconds_per_image"), (int, float))
        else default_server.PICTURE_SECONDS
    ) + CHECK_SECONDS
    estimate = server.expected_wait(status, len(todo)) + CHECK_SECONDS * len(todo)
    end = _deadline(tools, timeout, started)
    # Said up front: how many pictures this turn can hold, and how long.
    available = end - time.monotonic()
    fit = (
        0
        if available < per + CHECK_SECONDS
        else min(len(todo), 1 + int((available - per - CHECK_SECONDS) // per_picture))
    )
    await _status(
        tools,
        0,
        len(todo),
        estimate if fit >= len(todo) else per + per_picture * max(0, fit - 1),
        fit,
    )
    model = getattr(tools, "check_model", None)
    profile = getattr(model, "profile", None)
    strict = bool(getattr(model, "strict", False))
    spend = Spend(ceiling=CHECK_BUDGET_EUR)
    errors: list[str] = []
    drawn = 0
    # Still with false letters after their redraws, and without the words asked
    # (the font lacks a character): kept, and said.
    marked: list[str] = []
    unwritten: list[str] = []
    # Asked of a server that draws squares only: drawn square, and said.
    shaped = status.get("shapes") is True
    squares: list[str] = []
    for count, (position, item, key) in enumerate(todo):
        left = end - time.monotonic()
        # The first picture also waits for the jobs queued before it.
        needed = (per if count == 0 else per_picture - CHECK_SECONDS) + CHECK_SECONDS
        if left < needed:
            break
        writing = ROOM if item.text else NO_LETTERING
        subject = (
            item.description.rstrip(".") + "." + (" " + style + "." if style else "")
        )
        prompt = subject[: 1500 - len(writing)] + writing
        picture: Any = None
        verdict = "unchecked"
        garbled = False
        attempt = 0
        while attempt < (LETTERING_ATTEMPTS if garbled else ATTEMPTS):
            attempt += 1
            if garbled and BLANK_SURFACES not in writing:
                # Writing in it: drawn again from the scene alone.
                scene = await scene_alone(tools, item, style, call)
                if scene is not None:
                    look = " " + scene.style.rstrip(".") + "." if scene.style else ""
                    subject = scene.description.rstrip(".") + "." + look
                writing += BLANK_SURFACES
                prompt = subject[: 1500 - len(writing)] + writing
            seed = int.from_bytes(os.urandom(4), "big") % 2**31
            try:
                rendered = await server.render_set(
                    prompt,
                    [seed],
                    max(5.0, end - time.monotonic()),
                    **({"shape": sides(item.shape)} if shaped and item.shape else {}),
                )
            except Exception as error:  # noqa: BLE001 - the rest is said as left
                errors.append(str(getattr(error, "code", type(error).__name__)))
                break
            candidate = rendered[0] if rendered else None
            if candidate is None or not shown(candidate.nsfw):
                errors.append("picture_filtered_or_missing")
                continue
            picture = candidate
            if not isinstance(profile, str) or strict:
                break
            shows = f"The picture shows {item.label}: {item.description}"
            style_check = f"The picture is in the style of {style}" if style else ""
            unmet = await cpu_checks.unmet(
                [
                    statement
                    for statement in (shows, style_check, WRITING_SHOWN)
                    if statement
                ],
                candidate.image,
                profile,
                spend,
                call,
                errors,
            )
            if unmet is None:
                break
            garbled = WRITING_SHOWN not in unmet
            verdict = (
                "does_not_match"
                if shows in unmet or style_check in unmet
                else "matches"
            )
            # Drawn again for what the check found wrong; "no writing shown"
            # (unmet by design for a picture without writing) is no defect.
            wrong = shows in unmet or style_check in unmet or garbled
            if not wrong or end - time.monotonic() < per_picture:
                break
        if picture is None:
            if errors and errors[-1] not in {"picture_filtered_or_missing"}:
                break
            continue
        scene_png = b""
        written = ""
        if item.text:
            complete = await words_set(picture.image, item.text)
            written = "not set" if complete is None else "set by code"
            if complete is None:
                unwritten.append(item.label)
            else:
                scene_png, picture.image = _png(picture.image), complete
        if garbled:
            marked.append(item.label)
        png = _png(picture.image)
        reference = await asyncio.to_thread(
            _save,
            folder,
            key,
            item.label,
            _jpeg(picture.image),
            verdict,
            png,
            item.shape,
            words_of(item) if scene_png else None,
            scene_png,
        )
        if not shaped and item.shape and len(set(sides(item.shape))) == 2:
            squares.append(item.label)
        results[position] = dict(
            label=item.label, reference=reference, checked=verdict, reused=False
        )
        if written:
            results[position]["writing"] = written
        if size := measured(png):
            results[position]["size"] = size
        drawn += 1
        if drawn == len(todo):
            continue  # the next status is the document's own
        await _status(
            tools,
            drawn,
            len(todo),
            per_picture * (len(todo) - drawn),
        )
    if (
        model is not None
        and spend.total > 0
        and isinstance(getattr(model, "spent", None), Decimal)
    ):
        model.spent += spend.total
    left_items = [r["label"] for r in results if "reference" not in r]
    pending = getattr(tools, "pictures_pending", None)
    if isinstance(pending, list):
        # They cannot be drawn in this turn: the answer says them.
        pending[:] = left_items
    kept = [r for r in results if "reference" in r]
    if copies:
        await workspace_copies(tools, kept, end)
    output: dict[str, Any] = dict(
        pictures=kept,
        seconds_per_picture=round(per_picture, 1),
    )
    notes = []
    mismatched = [r["label"] for r in results if r.get("checked") == "does_not_match"]
    if mismatched:
        notes.append(
            "These pictures do not clearly show their item after a redraw: "
            + ", ".join(mismatched)
            + ". The answer must say so."
        )
    if squares:
        notes.append(
            "Only square pictures can be drawn here: "
            + ", ".join(squares)
            + " came square. Fill the shape asked when composing the file."
        )
    if marked:
        notes.append(
            "These pictures still carry false letters after their redraws: "
            + ", ".join(marked)
            + ". Look at each one; crop or cover them when composing the file, "
            "and say it in the answer if they still show."
        )
    if unwritten:
        notes.append(
            "The words could not be set on these pictures: "
            + ", ".join(unwritten)
            + ". Set them yourself in the layout."
        )
    if left_items:
        rest = round(per_picture * len(left_items))
        output["not_drawn"] = left_items
        output["seconds_needed_for_the_rest"] = rest
        notes.append(
            f"{len(left_items)} pictures were not drawn in the time of this turn "
            f"(about {rest} s more are needed): {', '.join(left_items)}. Deliver "
            "the document with the pictures drawn now; the answer must say which "
            "pictures are missing and offer to continue, which draws only those."
        )
    if notes:
        output["note"] = " ".join(notes)
    logging.getLogger(__name__).warning(
        json.dumps(
            {
                "event": "work_pictures",
                "asked": len(request.items),
                "reused": len(request.items) - len(todo),
                "drawn": drawn,
                "left": len(left_items),
                # Kept though they carry false letters, or their check said
                # they miss their item.
                "marked": len(marked),
                "unmatched": len(mismatched),
                "seconds": round(time.monotonic() - started, 1),
                "estimate": round(estimate, 1),
                "check_eur": str(spend.total),
                "errors": errors[:5],
            }
        )
    )
    return output


# ---------------------------------------------------------------------------
# The plan, done by code before the agent writes (T8: code plans and checks,
# the model decides the content). On staging -87 (2026-11-16) the agent left
# make_pictures aside and wrote a picture book with emoji, a poster asked
# "with a big illustration" had none, and a follow-up "pictures are missing"
# multiplied the emoji. For every file turn, one small JSON call reads the
# request and the conversation and lists the pictures the deliverable needs
# (none for most files); code then draws them, tells the agent where they are,
# and the publication checks that they are placed.

PLAN_SECONDS = 40.0
# The fast profile, reasoning off (p90 measured on staging: see the PR).
FAST_PLAN_SECONDS = 20.0
PLAN_BUDGET_EUR = Decimal("0.01")
PLAN_TOKENS = 1200
PLAN_SYSTEM = (
    "You plan the pictures a requested file needs before it is written. You "
    "receive the person's latest message, their earlier messages and the "
    "assistant's last answer. List the pictures the file must show: when the "
    "person asks for pictures, images, illustrations, drawings or photos (one "
    "per item, word, dish, step, animal... as they ask), or when the kind of "
    "file they ask for cannot do without them as they describe it. A follow-up "
    "that says pictures are missing or asks to finish needs the pictures of "
    "the whole file again, every item including those already drawn: they "
    "are reused. Most files "
    "(reports, letters, tables, plain slides) need none: return an empty list. "
    "Emoji or symbols are not pictures: set emoji_requested true only when the "
    "person asks for emoji or symbols themselves. Each picture has a label "
    "(the word or name as the file shows it, in the person's language) and a "
    "description in English of what it shows, concrete and visual, in at "
    "most 25 words, describing the subject only, never writing (titles, dates "
    "and names belong to the file's text, not to the picture) nor the printed "
    "thing it is for; text holds "
    "the words to set on the picture, one entry per line, only when the person "
    "asks for words on the picture itself, else it is empty; shape is the width:height the picture must "
    "fill, between 1:2 and 2:1 (empty when nothing says it). Reply with "
    'JSON only: {"pictures": [{"label": "...", "description": "...", "text": [], "shape": ""}], '
    '"style": "one shared look in English, or empty", "emoji_requested": false}'
    ", at most 16 pictures."
)


class Plan(BaseModel):
    model_config = ConfigDict(extra="ignore")

    pictures: list[Item] = Field(default_factory=list, max_length=16)
    style: str = Field(default="", max_length=300)
    emoji_requested: bool = False


def plan_messages(
    request: str, earlier: list[str], answer: str
) -> list[dict[str, Any]]:
    data = {
        "latest_message": request[:4000],
        "earlier_messages": [text[:1500] for text in earlier[-3:]],
        "assistant_last_answer": answer[:1500],
    }
    return [
        {"role": "system", "content": PLAN_SYSTEM},
        {"role": "user", "content": json.dumps(data, ensure_ascii=False)},
    ]


def parse_plan(reply: str) -> Plan | None:
    from packages.model_json import object_content

    try:
        return Plan.model_validate(object_content(reply))
    except ValueError:
        return None


def plan_profiles(tools: Any) -> list[tuple[str, float]]:
    """The profiles a plan (or a check) is asked on, in order, with their time.

    First the fast profile of the "deliverable_plan" role, reasoning off: on
    the turn's own profile with reasoning a plan took 5 to 31 s and timed out
    at 45 s on staging -91, and the picture book was written without pictures.
    Then, once, the turn's own profile.
    """
    from packages.profiles import picture_profile

    model = getattr(tools, "check_model", None)
    turn = getattr(model, "profile", None)
    found: list[tuple[str, float]] = []
    fast = picture_profile("deliverable_plan")
    if isinstance(fast, str):
        found.append((fast, FAST_PLAN_SECONDS))
    if isinstance(turn, str) and turn not in {name for name, _ in found}:
        found.append((turn, PLAN_SECONDS))
    return found


async def ask(
    tools: Any,
    messages: list[dict[str, Any]],
    tokens: int,
    event: str,
    call: Any,
    read: Any,
) -> Any:
    """One small JSON call on the plan profiles, the next one after a failure
    or a reply `read` cannot use; its cost is added to the turn. None when
    every profile failed."""
    from services.orchestrator.deliverable_check import _complete

    model = getattr(tools, "check_model", None)
    for profile, seconds in plan_profiles(tools):
        payload: dict[str, Any] = {
            "messages": messages,
            "tools": [],
            "response_format": {"type": "json_object"},
            "profile": profile,
            "max_tokens": tokens,
            "timeout": seconds,
            "budget_eur": str(PLAN_BUDGET_EUR),
            "reasoning_effort": "none",
            "reasoning_disabled": True,
            "sampling_temperature": 0.0,
            "single_attempt": True,
            "local_enabled": False,
        }
        if getattr(model, "strict", False):
            payload["privacy"] = "strict"
        started = time.monotonic()
        try:
            reply = await (call or _complete)(payload, seconds + 5)
        except Exception as error:  # noqa: BLE001 - the next profile is asked
            logging.getLogger(__name__).warning(
                json.dumps(
                    {
                        "event": event + "_failed",
                        "error": type(error).__name__,
                        "seconds": round(time.monotonic() - started, 1),
                    }
                )
            )
            continue
        try:
            cost = Decimal(str(reply.get("cost_eur") or 0))
        except ArithmeticError:
            cost = Decimal(0)
        if (
            model is not None
            and cost.is_finite()
            and cost > 0
            and isinstance(getattr(model, "spent", None), Decimal)
        ):
            model.spent += cost
        value = read(str(reply.get("text") or ""))
        logging.getLogger(__name__).warning(
            json.dumps(
                {
                    "event": event if value is not None else event + "_unreadable",
                    "seconds": round(time.monotonic() - started, 1),
                    "cost_eur": str(cost),
                }
            )
        )
        if value is not None:
            return value
    return None


async def plan(tools: Any, request: str, *, call: Any = None) -> Plan | None:
    """The pictures the requested file needs; None when no plan could be made
    (the turn then remembers it: tools.picture_plan_failed)."""
    if not request.strip():
        return None
    earlier = [
        text
        for text in (getattr(tools, "earlier_requests", None) or [])
        if isinstance(text, str)
    ]
    answers = getattr(tools, "earlier_answers", None) or []
    messages = plan_messages(request, earlier, str(answers[-1]) if answers else "")
    planned = await ask(tools, messages, PLAN_TOKENS, "picture_plan", call, parse_plan)
    if isinstance(planned, Plan):
        return planned
    tools.picture_plan_failed = True
    return None


PLACE = (
    "\n\nPictures for this file were drawn before you started (make_pictures, "
    "checked against their items): {pictures}. Place each one in the section "
    "of its item as its own Markdown line ![label](reference) (for slides: in "
    "the slide's images). Do not replace a picture with an emoji or a symbol. "
    "Write the items as the person gave them and add nothing the request did "
    "not ask for (no exercises, annotations, variants or extra lines). Every "
    "item of the request stays in the file, in its place: an item whose "
    "picture is not drawn yet keeps its section, with one short line saying "
    "that its picture will come."
)
EARLIER = (
    " Pictures drawn earlier in this conversation that the list above does "
    "not hold: {pictures}. Place one only in the section of an item of the "
    "file that has no picture above; never two pictures for one item, and "
    "never more pictures than the request asks."
)
NO_PLAN = (
    "\n\nThe pictures this file needs could not be planned before you started. "
    "If the request asks for pictures, images, illustrations or photos, draw "
    "them first with make_pictures and place each one; never replace them "
    "with emoji or symbols unless the person asked for emoji."
)
LEFT = (
    " These pictures could not be drawn in this turn: {labels} (about {seconds} "
    "s more are needed). Keep their sections, with their item and a short "
    "line saying the picture will come; the answer must say they are missing "
    "and offer to continue, which draws only those."
)


def settled(tools: Any) -> None:
    """The plan settled the pictures of this turn: the agent no longer draws.

    On staging -93 the follow-up turn drew its pictures by plan, then the
    agent called make_pictures eight more times with no time left, and the
    turn ended on its time limit without publishing anything. Once code has
    planned (and drawn) the pictures, the tool leaves the agent's tools and a
    late call is refused with what to do instead.
    """
    tools.pictures_prepared = True
    selection = getattr(tools, "selection", None)
    groups = getattr(selection, "groups", None)
    if isinstance(groups, dict):
        for name, members in list(groups.items()):
            if NAME in members:
                groups[name] = tuple(member for member in members if member != NAME)


async def _prepare(
    tools: Any, request: str, seconds: float, *, server: Any = None, call: Any = None
) -> Plan | None:
    """Plan the pictures of a file turn, draw them, tell the agent where they are."""
    if not enabled() or conversation_dir(tools) is None:
        return None
    started = time.monotonic()
    planned = await plan(tools, request, call=call)
    seconds -= time.monotonic() - started
    if planned is None:
        # No plan: the guarantee is not dropped in silence. The agent is told
        # to draw the pictures a request asks for itself, and the check of the
        # file judges them from the request (deliverable_check).
        tools.instructions = (getattr(tools, "instructions", "") or "") + NO_PLAN
        return None
    if not planned.pictures:
        tools.picture_plan = planned
        return planned
    tools.picture_plan = planned
    # The chat's plan shows the drawing as a step of its own (work_plan.py).
    from services.orchestrator import work_plan
    from services.orchestrator.work_progress import plan_label

    shown = work_plan.current.get()
    drawing = (
        shown.code_insert(plan_label(shown.language, "pictures"), "document")
        if shown
        else None
    )
    budget = seconds - WRITING_RESERVE_SECONDS
    arguments = json.dumps(
        {
            "items": [item.model_dump() for item in planned.pictures],
            "style": planned.style,
        }
    )
    try:
        result = await execute(
            tools, arguments, max(0.0, budget), server=server, call=call, copies=False
        )
    except ValueError as error:
        if shown is not None:
            shown.code_done(drawing, False)
        tools.instructions = (getattr(tools, "instructions", "") or "") + (
            "\n\nThe file needs pictures and none could be drawn: " + str(error)
        )
        return planned
    drawn = result.get("pictures") or []
    if shown is not None:
        shown.code_done(drawing, bool(drawn))
    text = PLACE.format(
        pictures="; ".join(f"{p['label']} -> {p['reference']}" for p in drawn) or "none"
    )
    # Every picture this conversation already has, whatever this plan listed:
    # a follow-up planned only the missing items and the file lost the
    # pictures of the turn before (staging -95).
    current = {str(p["reference"]) for p in drawn}
    earlier = {
        reference: entry["label"]
        for reference, entry in described(tools).items()
        if reference not in current
    }
    if earlier:
        text += EARLIER.format(
            pictures="; ".join(f"{label} -> {ref}" for ref, label in earlier.items())
        )
    tools.pictures_earlier = earlier
    if result.get("not_drawn"):
        text += LEFT.format(
            labels=", ".join(result["not_drawn"]),
            seconds=result.get("seconds_needed_for_the_rest", 0),
        )
    tools.instructions = (getattr(tools, "instructions", "") or "") + text
    tools.pictures_drawn = {str(p["reference"]): str(p["label"]) for p in drawn}
    return planned


async def prepare(
    tools: Any, request: str, seconds: float, *, server: Any = None, call: Any = None
) -> Plan | None:
    """Plan the pictures of a file turn, draw them, tell the agent where they
    are; once planned, the pictures are settled for the rest of the turn."""
    planned = await _prepare(tools, request, seconds, server=server, call=call)
    if planned is not None:
        settled(tools)
    return planned
