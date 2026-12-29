"""A reduced copy of a large picture, to show in its place.

A picture a turn made is stored and downloaded as it is. Its preview is the
picture itself while it is small enough to be one; above that, a copy made
here: fewer pixels, lossy, the same proportions, transparency and colour
profile. The copy is only what a page shows: a picture that cannot be copied
(several frames, an unusual pixel format, no time) is shown itself, and is
never refused for it.

Decoding costs memory in proportion to the pixels, whatever the size of the
file: MAX_PIXELS bounds every picture Atlas opens, and the copy is made in a
child process with its own limits (reduce_picture).
"""

from __future__ import annotations

import io
import logging
import subprocess
import sys
import threading
from pathlib import Path

# Far above any poster or panel, below what decoding could not hold: four
# bytes a pixel are 200 MB.
MAX_PIXELS = 50_000_000
# What a copy keeps at most: enough to read a page of text on it.
COPY_PIXELS = 4_000_000
COPY_SIDE = 8192
COPY_MIME = "image/webp"
QUALITY = 85
MOST_SHRINK = 0.9
MIN_SIDE = 16
# The child: twice the decoded picture (its conversion), and the interpreter.
CHILD_BYTES = 768 * 1024 * 1024
CHILD_SECONDS = 20

PROGRAM = f"""
import resource, sys
resource.setrlimit(resource.RLIMIT_CPU, ({CHILD_SECONDS}, {CHILD_SECONDS}))
resource.setrlimit(resource.RLIMIT_AS, ({CHILD_BYTES}, {CHILD_BYTES}))
from packages.picture_copy import reduced
sys.stdout.buffer.write(reduced(sys.stdin.buffer.read(), int(sys.argv[1])) or b"")
"""

# One picture decoded at a time in a service process.
_slot = threading.BoundedSemaphore(1)


def reduced(raw: bytes, limit: int) -> bytes | None:
    """The copy of a picture within limit bytes, or None when it has none."""
    from PIL import Image, ImageOps

    with Image.open(io.BytesIO(raw)) as picture:
        width, height = picture.size
        if width * height > MAX_PIXELS or getattr(picture, "n_frames", 1) != 1:
            return None
        profile = picture.info.get("icc_profile")
        scale = min(
            1.0,
            (COPY_PIXELS / (width * height)) ** 0.5,
            COPY_SIDE / max(width, height),
        )
        size = (max(1, int(width * scale)), max(1, int(height * scale)))
        # A JPEG is decoded near the size asked, not whole.
        picture.draft("RGB", size)
        if picture.mode in {"RGB", "RGBA", "L"} and "transparency" not in picture.info:
            shown: Image.Image = picture
        elif picture.mode in {"1", "L", "LA", "P", "PA", "RGB"}:
            shown = picture.convert("L" if picture.mode == "1" else "RGBA")
        else:
            return None
        # The way up a camera recorded: the copy carries no such note.
        copy = ImageOps.exif_transpose(
            shown.resize(size, Image.Resampling.LANCZOS, reducing_gap=2.0)
        )
    while min(copy.size) >= MIN_SIDE:
        out = io.BytesIO()
        # method: the encoder's effort, of 6 (its size changes little).
        copy.save(out, "WEBP", quality=QUALITY, method=2, icc_profile=profile or b"")
        if out.tell() <= limit:
            return out.getvalue()
        # The size of a copy follows its pixels: the next one is aimed below.
        shrink = min(MOST_SHRINK, (limit / out.tell()) ** 0.5 * 0.95)
        copy = copy.resize(
            (int(copy.width * shrink), int(copy.height * shrink)),
            Image.Resampling.LANCZOS,
        )
    return None


def reduce_picture(raw: bytes, limit: int, timeout: float) -> bytes | None:
    """The copy made in a bounded child, or None (the reason is logged)."""
    log = logging.getLogger(__name__)
    if not _slot.acquire(timeout=max(0.0, timeout - 1)):
        log.warning("picture_copy_unavailable reason=busy")
        return None
    try:
        result = subprocess.run(
            [sys.executable, "-c", PROGRAM, str(limit)],
            input=raw,
            capture_output=True,
            timeout=max(1.0, min(timeout, CHILD_SECONDS)),
            cwd=Path(__file__).resolve().parents[1],
            env={},
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        log.warning("picture_copy_unavailable reason=%s", type(error).__name__)
        return None
    finally:
        _slot.release()
    if result.returncode != 0 or not 0 < len(result.stdout) <= limit:
        log.warning("picture_copy_unavailable reason=exit_%s", result.returncode)
        return None
    log.info("picture_copied bytes=%d copy=%d", len(raw), len(result.stdout))
    return result.stdout
