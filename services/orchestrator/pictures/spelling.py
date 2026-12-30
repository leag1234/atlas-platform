"""Whether the words asked inside a picture are really written there.

A vision model that is asked "does it read SUMMER FAIR?" reads the word it was
told, not the letters: on 20 readings of delivered posters with a misspelled
word it never saw the fault (2026-12-30). Asked to copy what is written letter
by letter, knowing nothing of what was wanted, it gave the faulty letters every
time. So the model only copies, and code compares.

An accent is sometimes lost in the copy: letters are compared without accents,
case or punctuation.
"""

from __future__ import annotations

import base64
from collections.abc import Sequence
from dataclasses import dataclass
import difflib
import io
import re
import unicodedata

# How a picture is looked at. Without it the reader gave a word half hidden
# behind a shape as if it were whole, 5 times of 5; with it, never.
LOOK = (
    "You look at one image and answer the question precisely and literally. "
    "Describe only what is visible. If something asked about is not clearly "
    "visible, say so."
)
COPY = (
    "Copy every piece of writing in this picture, one line each, exactly as "
    "drawn: letter by letter with a hyphen between the letters of a word (for "
    "example H-O-U-S-E). Words may be misspelled: do not correct them. Of a word "
    "partly hidden or cut off, copy only the letters that show. Nothing else."
)
COPY_TOKENS = 800
# Small lettering is read enlarged to this width.
COPY_WIDTH = 1536
COPY_BYTES = 560_000
# Below this likeness a word of the picture is another word, not a misspelling.
LIKE = 0.6


def enlarged(raw: bytes) -> tuple[bytes, str]:
    """The picture as it is given to be copied, and its type: enlarged when it
    is small, and as heavy as a request may carry (examiner.LOOK_BYTES)."""
    from PIL import Image

    with Image.open(io.BytesIO(raw)) as opened:
        picture = opened.convert("RGB")
    width = COPY_WIDTH
    while True:
        height = max(1, width * picture.height // picture.width)
        sized = picture.resize((width, height), Image.Resampling.LANCZOS)
        for kind, options in (
            ("PNG", {}),
            ("JPEG", {"quality": 90}),
            ("JPEG", {"quality": 75}),
        ):
            output = io.BytesIO()
            sized.save(output, kind, **options)
            if len(output.getvalue()) <= COPY_BYTES or width < 200:
                return output.getvalue(), "image/" + kind.lower()
        width = width * 3 // 4


def messages(raw: bytes) -> list[dict[str, object]]:
    """The request for the copy of one picture."""
    picture, kind = enlarged(raw)
    url = f"data:{kind};base64," + base64.b64encode(picture).decode("ascii")
    content = [
        {"type": "text", "text": COPY},
        {"type": "image_url", "image_url": {"url": url}},
    ]
    return [
        {"role": "system", "content": LOOK},
        {"role": "user", "content": content},
    ]


def lines(reply: str) -> list[str]:
    """The copied lines with their words put together again."""

    def word(token: str) -> str:
        # Spelled out, but for one piece at most ("D'-O-R-B-E").
        parts = token.split("-")
        whole = sum(len(part) > 1 for part in parts)
        return "".join(parts) if whole == 0 or len(parts) > 2 > whole else token

    joined = (" ".join(map(word, line.split())) for line in reply.splitlines())
    return [line for line in joined if line]


def letters(text: str) -> str:
    folded = unicodedata.normalize("NFKD", text.casefold())
    return "".join(c for c in folded if c.isalnum())


def words(text: str) -> list[str]:
    found = (letters(token) for token in re.split(r"[\s\-–—/|·•]+", text))
    return [word for word in found if word]


@dataclass(frozen=True)
class Comparison:
    """Whether the wanted words are written; those that are not, each with the
    closest word of the picture ("" when none is like it); and the words of
    the picture that were not wanted."""

    written: bool
    missing: tuple[tuple[str, str], ...]
    others: tuple[str, ...]


def compare(wanted: str, copied: Sequence[str]) -> Comparison:
    """The wanted text against the copied lines, letter for letter."""
    asked, shown = words(wanted), [w for line in copied for w in words(line)]
    whole = "".join(asked)
    # Together, whatever the breaks: a word cut over two lines is still there.
    for start in range(len(shown)):
        run = ""
        for end in range(start, len(shown)):
            run += shown[end]
            if run == whole:
                rest = shown[:start] + shown[end + 1 :]
                return Comparison(True, (), tuple(w for w in rest if w not in asked))
            if not whole.startswith(run):
                break
    left = list(shown)
    absent = []
    for word in asked:
        if word in left:
            left.remove(word)
        else:
            absent.append(word)
    missing = []
    for word in absent:
        close = difflib.get_close_matches(word, left, 1, LIKE)
        if close:
            left.remove(close[0])
        missing.append((word, close[0] if close else ""))
    return Comparison(
        not missing and bool(asked),
        tuple(missing),
        tuple(w for w in left if w not in asked),
    )


def said(wanted: str, copied: Sequence[str]) -> str:
    """The comparison in words, for who judges the picture."""
    found = compare(wanted, copied)
    copy = " / ".join(copied) or "no writing"
    if found.written:
        return f'The words "{wanted}" are written, letter for letter. Copy: {copy}'
    gaps = ", ".join(
        f'"{word}" is not written'
        + (f' (the picture reads "{close}")' if close else "")
        for word, close in found.missing
    )
    return (
        f'The words "{wanted}" are NOT written as asked: {gaps}. Copied letter by '
        f"letter: {copy}"
    )
