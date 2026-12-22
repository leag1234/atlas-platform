"""A drawing written as SVG code in an answer is shown as the drawing.

The person asked for a diagram and saw a large block of SVG code (production,
2026-12-22): the interface renders Mermaid but shows an SVG fence as code. Any
fenced block whose content is a well-formed SVG document becomes a stored picture
with a link to download the file; the code stays available in that file. The
stored file is inert wherever it is opened: the interface shows it as an image,
and Atlas serves it with a sandboxing content policy (no script, no outside
request). Anything else is left as it was.
"""

from __future__ import annotations

import hashlib
import xml.etree.ElementTree as ET
from typing import Any

_MAX_BYTES = 96_000


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower()


def safe_svg(text: str) -> str | None:
    """The SVG document if it is a well-formed SVG of bounded size, else None."""
    body = text.strip()
    if not body.startswith("<svg") and not body.startswith("<?xml"):
        return None
    if len(body.encode()) > _MAX_BYTES:
        return None
    try:
        root = ET.fromstring(body)
    except ET.ParseError:
        return None
    if _local(root.tag) != "svg":
        return None
    if "xmlns" not in body.split(">", 1)[0]:
        body = body.replace("<svg", '<svg xmlns="http://www.w3.org/2000/svg"', 1)
    return body


def _title(svg: str) -> str:
    """The drawing's own title when it has one, for the picture's description."""
    for element in ET.fromstring(svg).iter():
        if _local(element.tag) == "title" and (element.text or "").strip():
            return " ".join((element.text or "").split())[:120].replace("]", ")")
    return "SVG"


def as_pictures(text: str, images: list[Any], lang: str = "en") -> str:
    """Replace each fenced SVG document by its stored picture and a download link."""
    from services.orchestrator.image_store import store_svg
    from services.orchestrator.pictures.texts import language_code
    from services.orchestrator.pictures.texts import text as wording

    def picture(content: str) -> str | None:
        svg = safe_svg(content)
        if svg is None:
            return None
        # The streamed answer and the recorded one carry the same block: one file.
        digest = hashlib.sha256(svg.encode()).hexdigest()
        known = [image for image in images if image.get("svg_digest") == digest]
        if known:
            reference = str(known[0]["reference"])
        else:
            try:
                reference = store_svg(svg)
            except (OSError, ValueError):
                return None
            images.append(
                {"reference": reference, "kind": "drawing_svg", "svg_digest": digest}
            )
        download = wording(language_code(lang), "download", filename="diagram.svg")
        return f"![{_title(svg)}]({reference})\n\n[{download}]({reference}?download=1)"

    # Fenced blocks read in one pass: an opening fence, its tag, the body up to
    # the next fence. The prose is never read.
    text = text or ""
    out: list[str] = []
    position = 0
    while True:
        start = text.find("```", position)
        if start < 0:
            break
        line_end = text.find("\n", start + 3)
        if line_end < 0:
            break
        end = text.find("```", line_end + 1)
        if end < 0:
            break
        shown = picture(text[line_end + 1 : end])
        out.append(text[position:start])
        out.append(shown if shown is not None else text[start : end + 3])
        position = end + 3
    out.append(text[position:])
    return "".join(out)
