"""A drawing written as SVG code in an answer is shown as the drawing.

The person asked for a diagram and saw a large block of SVG code (production,
2026-12-22): the interface renders Mermaid but shows an SVG fence as code. Any
fenced block whose content is an SVG document becomes a stored picture with a
link to download the file; the code stays available in that file. Only safe
SVG is stored (no script, no event handler, no external reference): the file is
served from Atlas's own origin. Anything else is left as it was.
"""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from typing import Any

_FORBIDDEN = {"script", "foreignobject", "iframe", "object", "embed", "audio", "video"}
_MAX_BYTES = 96_000
_WORDS = {
    "en": ("Drawing", "Download the SVG file"),
    "fr": ("Dessin", "Télécharger le fichier SVG"),
    "de": ("Zeichnung", "SVG-Datei herunterladen"),
    "es": ("Dibujo", "Descargar el archivo SVG"),
    "it": ("Disegno", "Scarica il file SVG"),
}


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower()


def safe_svg(text: str) -> str | None:
    """The SVG document if it is well formed and inert, else None."""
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
    for element in root.iter():
        if _local(element.tag) in _FORBIDDEN:
            return None
        for name, value in element.attrib.items():
            key = _local(name)
            if key.startswith("on"):
                return None
            if key == "href" and not (
                value.startswith("#") or value.startswith("data:image/")
            ):
                return None
            if "url(" in value and not re.fullmatch(
                r"[^()]*url\(#[^()]*\)[^()]*", value
            ):
                return None
            if "javascript:" in value.lower():
                return None
    if "xmlns" not in body.split(">", 1)[0]:
        body = body.replace("<svg", '<svg xmlns="http://www.w3.org/2000/svg"', 1)
    return body


def as_pictures(text: str, images: list[Any], lang: str = "en") -> str:
    """Replace each fenced SVG document by its stored picture and a download link."""
    from services.orchestrator.image_store import store_svg

    alt, download = _WORDS.get((lang or "en")[:2], _WORDS["en"])

    def picture(language: str, content: str) -> str | None:
        if language.lower() not in {"", "svg", "xml", "html"}:
            return None
        svg = safe_svg(content)
        if svg is None:
            return None
        try:
            reference = store_svg(svg)
        except (OSError, ValueError):
            return None
        images.append({"reference": reference, "kind": "answer_svg"})
        return f"![{alt}]({reference})\n\n[{download}]({reference}?download=1)"

    # Fenced blocks read in one pass: an opening fence, its language tag, the body
    # up to the next fence. The prose is never read.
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
        language = text[start + 3 : line_end].strip()
        shown = (
            picture(language, text[line_end + 1 : end]) if " " not in language else None
        )
        out.append(text[position:start])
        out.append(shown if shown is not None else text[start : end + 3])
        position = end + 3
    out.append(text[position:])
    return "".join(out)
