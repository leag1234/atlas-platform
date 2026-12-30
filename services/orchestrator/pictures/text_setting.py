"""Words set on a CPU picture by code (a name on a logo, a greeting on a card).

The image model letters badly, so it is asked for a wordless picture with a
plain empty band (rewrite.RESERVE) and code sets the words the user wrote,
as the diagram labels are set:

1. the band: the horizontal band of the picture with the least detail
   (mean gradient), the middle of the picture slightly penalised since the
   subject is usually there;
2. the size: the largest that fits the band and 90 % of the width, lines
   broken at spaces when a line is too wide (at most four lines);
3. the colour: dark or white ink, whichever contrasts most with the
   background under the words; when the darkest or lightest part of that
   background gives less than 4.5:1 (WCAG AA), a plate goes behind them.
   Lines given with their sizes (a title, its date, its place) keep them, and
   take the picture's own darkest or lightest colour when it contrasts as well.

The font is Liberation Sans Bold (SIL Open Font License 1.1), which covers
Latin, Greek and Cyrillic, so accents, apostrophes and quotation marks are
drawn as written; a character the font lacks is reported. The same
placement is returned so the SVG artifact holds the words as real SVG text
(cpu_finish.document), which a later change can edit.
"""

from __future__ import annotations

from itertools import combinations
from typing import Any

import numpy as np
from PIL import Image, ImageDraw, ImageFont

from services.orchestrator.pictures import render

FONT_FILE = "LiberationSans-Bold.ttf"
SVG_FONT = "'Liberation Sans', Arial, Helvetica, sans-serif"
MIN_SIZE = 20
MAX_SIZE = 110
MAX_LINES = 4
CONTRAST = 4.5
LINE_HEIGHT = 1.2
WIDTH_SHARE = 0.9
DARK = (28, 28, 34)
LIGHT = (255, 255, 255)
PLATE_OPACITY = 0.86
# A colour of the picture can be the ink when it covers this much of it.
OWN_INK_SHARE = 0.01
# A step of grey that belongs to a drawn thing, the side of the cells it is
# looked for in, and the share of such cells under words on a calm part.
EDGE = 0.16
CELL = 12
CALM = 0.003
# What a smaller title must gain in calm to be preferred when no place is calm
# (a sky full of clouds): the share of cells per point of size.
SMALLER = 0.002
# Share of the picture height a band takes for one line, then for each more.
BAND_FIRST = 0.15
BAND_MORE = 0.08
BAND_MOST = 0.36
MIDDLE_PENALTY = 0.6
# A band grows over the plain rows next to it (detail below this level, or
# below 1.5 times its own) so short words in a wide empty area get bigger.
PLAIN_ROW = 0.004
NOTDEF = "\U0010fffd"

Font = ImageFont.FreeTypeFont


def font(size: int) -> Font | None:
    for folder in render.font_directories():
        try:
            return ImageFont.truetype(f"{folder}/{FONT_FILE}", size)
        except OSError:
            continue
    return None


def missing_glyphs(face: Font, words: str) -> list[str]:
    """Characters of `words` the font draws as its missing-glyph box."""
    empty = face.getmask(NOTDEF)
    blank = (empty.size, bytes(empty))
    found: list[str] = []
    for char in dict.fromkeys(words):
        if char.isspace():
            continue
        mask = face.getmask(char)
        if (mask.size, bytes(mask)) == blank and char not in found:
            found.append(char)
    return found


def luminance(rgb: np.ndarray) -> np.ndarray:
    """WCAG relative luminance of sRGB values (0..255), last axis RGB."""
    c = np.asarray(rgb, dtype=np.float64) / 255.0
    linear = np.where(c <= 0.04045, c / 12.92, ((c + 0.055) / 1.055) ** 2.4)
    return np.asarray(linear @ np.array([0.2126, 0.7152, 0.0722]))


def contrast(first: float, second: float) -> float:
    high, low = max(first, second), min(first, second)
    return (high + 0.05) / (low + 0.05)


def detail(picture: Image.Image, share: float = WIDTH_SHARE) -> np.ndarray:
    """Per row of the picture, the mean gradient (0..1) of the centred
    columns the words take (`share` of the width)."""
    grey = np.asarray(picture.convert("L"), dtype=np.float64) / 255.0
    margin = int(grey.shape[1] * (1 - min(max(share, 0.1), 1.0)) / 2)
    grey = grey[:, margin : grey.shape[1] - margin]
    gx = np.abs(np.diff(grey, axis=1))[:-1, :]
    gy = np.abs(np.diff(grey, axis=0))[:, :-1]
    rows = np.asarray((gx + gy).mean(axis=1))
    return np.concatenate([rows, rows[-1:]])


def band_height(height: int, lines: int) -> int:
    return int(height * min(BAND_MOST, BAND_FIRST + BAND_MORE * (lines - 1)))


def band(
    picture: Image.Image, lines: int, share: float = WIDTH_SHARE
) -> tuple[int, int, float]:
    """(top, bottom, mean detail) of the emptiest band for `lines` lines of
    words `share` of the picture wide, grown over the plain rows around it."""
    height = picture.height
    size = band_height(height, lines)
    rows = detail(picture, share)
    cumulative = np.concatenate([[0.0], np.cumsum(rows)])
    edge = int(height * 0.02)
    best: tuple[float, int, float] | None = None
    for top in range(edge, max(edge + 1, height - size - edge), max(1, height // 96)):
        mean = float((cumulative[top + size] - cumulative[top]) / size)
        centre = (top + size / 2) / height
        middle = 1.0 - abs(centre - 0.5) * 2.0
        score = mean * (1.0 + MIDDLE_PENALTY * middle) + 1e-4 * middle
        if best is None or score < best[0]:
            best = (score, top, mean)
    assert best is not None
    top, bottom = best[1], best[1] + size
    plain = max(PLAIN_ROW, 1.5 * best[2])
    most = int(height * BAND_MOST)
    while bottom - top < most and top > edge and rows[top - 1] <= plain:
        top -= 1
    while bottom - top < most and bottom < height - edge and rows[bottom] <= plain:
        bottom += 1
    return top, bottom, best[2]


def _wrap(face: Font, line: str, width: float) -> list[str]:
    words = line.split(" ")
    out: list[str] = []
    current = ""
    for word in words:
        trial = (current + " " + word).strip()
        if current and face.getlength(trial) > width:
            out.append(current)
            current = word
        else:
            current = trial
    if current:
        out.append(current)
    return out


def _balanced(face: Font, line: str, parts: int) -> list[str] | None:
    """`line` broken at spaces into `parts` lines of the most even width
    (ties: the longer line first), or None when it has too few words."""
    words = line.split(" ")
    if len(words) < parts:
        return None
    if len(words) > 14:
        return _wrap(face, line, face.getlength(line) / parts + 1)[:parts]
    best: tuple[float, float, list[str]] | None = None
    for cuts in combinations(range(1, len(words)), parts - 1):
        bounds = (0, *cuts, len(words))
        lines = [" ".join(words[i:j]) for i, j in zip(bounds, bounds[1:])]
        widths = [face.getlength(item) for item in lines]
        key = (max(widths), -widths[0])
        if best is None or key < best[:2]:
            best = (key[0], key[1], lines)
    return best[2] if best else None


def _largest(lines: list[str], width: float, height: float) -> int:
    """The largest size (MIN_SIZE at least) at which `lines` fit the box."""
    for size in range(MAX_SIZE, MIN_SIZE - 1, -1):
        face = font(size)
        if face is None:
            return MIN_SIZE
        widest = max(face.getlength(line) for line in lines)
        if widest <= width and len(lines) * size * LINE_HEIGHT <= height:
            return size
    return MIN_SIZE


def fit(words: list[str], width: float, height: float) -> tuple[int, list[str]]:
    """(size, lines): the largest size at which the words fit the box. One
    line of words is broken into even lines only when that makes them a
    quarter bigger for each line added; several lines (as the user wrote
    them) are broken at spaces only when a line is too wide."""
    face = font(100)
    if face is None:
        return MIN_SIZE, list(words)
    if len(words) == 1:
        best_size, best_lines = _largest(words, width, height), list(words)
        for parts in range(2, MAX_LINES + 1):
            lines = _balanced(face, words[0], parts)
            if lines is None:
                break
            size = _largest(lines, width, height)
            if size >= best_size * 1.25:
                best_size, best_lines = size, lines
        return best_size, best_lines
    lines = list(words)
    for size in range(MAX_SIZE, MIN_SIZE - 1, -2):
        face = font(size)
        if face is None:
            return MIN_SIZE, lines
        lines = [part for line in words for part in _wrap(face, line, width)]
        if len(lines) > MAX_LINES:
            continue
        widest = max(face.getlength(line) for line in lines)
        if widest <= width and len(lines) * size * LINE_HEIGHT <= height:
            return size, lines
    return MIN_SIZE, lines


def _sized(
    words: list[str], scales: list[float], size: int, width: float
) -> tuple[list[int], list[str], float] | None:
    """(size of each line, lines, widest) with the largest line at `size`; a
    line too wide is broken at spaces, one break at most (more is a smaller
    title). None when it does not hold in the width."""
    sizes: list[int] = []
    lines: list[str] = []
    widest = 0.0
    for line, scale in zip(words, scales):
        own = max(MIN_SIZE, round(size * scale))
        face = font(own)
        if face is None:
            return None
        parts = _wrap(face, line, width)
        widest = max([widest, *(face.getlength(part) for part in parts)])
        sizes += [own] * len(parts)
        lines += parts
    if size > MIN_SIZE and (len(lines) > len(words) + 1 or widest > width):
        return None
    return sizes, lines, widest


def calm_place(
    picture: Image.Image, words: list[str], scales: list[float]
) -> tuple[list[int], list[str], float, float] | None:
    """(sizes, lines, widest, top): the largest block of these lines that lies
    on a calm part of the picture, touching no drawn thing; when none is calm,
    the best of the size and of the calm."""
    width, height = picture.size
    grey = np.asarray(picture.convert("L"), dtype=np.float64) / 255.0
    drawn = np.zeros(grey.shape)
    drawn[:-1, :-1] = (
        np.abs(np.diff(grey, axis=1))[:-1, :] + np.abs(np.diff(grey, axis=0))[:, :-1]
    ) > EDGE
    # By cells: the outline of a large plain shape is few pixels, many cells.
    tiles = drawn[: height // CELL * CELL, : width // CELL * CELL]
    tiles = tiles.reshape(height // CELL, CELL, width // CELL, CELL)
    touched = np.repeat(tiles.max(axis=(1, 3)), CELL, axis=0)
    touched = np.repeat(touched, CELL, axis=1)
    drawn[: touched.shape[0], : touched.shape[1]] = touched
    edge = int(height * 0.03)
    last: tuple[float, tuple[list[int], list[str], float, float]] | None = None
    for size in range(MAX_SIZE, MIN_SIZE - 1, -4):
        laid = _sized(words, scales, size, width * WIDTH_SHARE)
        if laid is None:
            continue
        sizes, lines, widest = laid
        block = sum(sizes) * LINE_HEIGHT
        if block > height * BAND_MOST and size > MIN_SIZE + 3:
            continue
        pad = max(sizes) * 0.35
        left = int(max(0.0, (width - widest) / 2 - pad))
        rows = drawn[:, left : width - left].mean(axis=1)
        above = np.concatenate([[0.0], np.cumsum(rows)])
        tall = int(block + pad)
        best: tuple[float, int] | None = None
        for top in range(edge, max(edge + 1, height - tall - edge), 4):
            busy = float((above[min(height, top + tall)] - above[top]) / tall)
            centre = abs((top + tall / 2) / height - 0.5) * 2.0
            score = busy + 1e-3 * (1.0 - centre)
            if best is None or score < best[0]:
                best = (score, top)
        assert best is not None
        found = (sizes, lines, widest, best[1] + pad / 2)
        if best[0] <= CALM:
            return found
        cost = best[0] - SMALLER * size
        if last is None or cost < last[0]:
            last = (cost, found)
    return last[1] if last else None


def own_ink(picture: Image.Image, region: np.ndarray) -> tuple[str, float] | None:
    """The picture's own colour that reads best over `region`, with its worst
    contrast; None when none reads well (then ink() decides)."""
    values = luminance(region.reshape(-1, 3).astype(np.float64))
    ends = [float(np.percentile(values, share)) for share in (5, 95)]
    small = picture.convert("RGB").resize((96, 96), Image.Resampling.NEAREST)
    small = small.quantize(16, kmeans=3)
    palette = small.getpalette() or []
    best: tuple[str, float] | None = None
    for count, index in small.getcolors() or []:
        assert isinstance(index, int)
        colour = tuple(palette[3 * index : 3 * index + 3])
        if count < OWN_INK_SHARE * 96 * 96 or len(colour) != 3:
            continue
        own = float(luminance(np.array(colour, dtype=np.float64)))
        worst = min(contrast(own, end) for end in ends)
        if worst >= CONTRAST and (best is None or worst > best[1]):
            best = (_hex((colour[0], colour[1], colour[2])), round(worst, 2))
    return best


def _hex(colour: tuple[int, int, int]) -> str:
    return "#{:02x}{:02x}{:02x}".format(*colour)


def ink(region: np.ndarray) -> dict[str, Any]:
    """The ink and plate for words over `region` (H x W x 3, 0..255)."""
    pixels = region.reshape(-1, 3).astype(np.float64)
    values = luminance(pixels)
    median = float(np.median(values))
    dark = float(luminance(np.array(DARK)))
    use_dark = contrast(dark, median) >= contrast(1.0, median)
    ink_lum = dark if use_dark else 1.0
    # The worst case is the background part nearest the ink: the darkest
    # part under dark ink, the lightest under white ink.
    order = np.argsort(values)
    worst_rgb = pixels[order[int((len(order) - 1) * (0.05 if use_dark else 0.95))]]
    worst = contrast(ink_lum, float(luminance(worst_rgb)))
    result: dict[str, Any] = {
        "fill": _hex(DARK if use_dark else LIGHT),
        "contrast": round(worst, 2),
        "plate": None,
    }
    if worst < CONTRAST:
        plate = np.array(LIGHT if use_dark else DARK, dtype=np.float64)
        opacity = PLATE_OPACITY
        mixed = plate * opacity + worst_rgb * (1 - opacity)
        if contrast(ink_lum, float(luminance(mixed))) < CONTRAST:
            opacity, mixed = 1.0, plate
        result["plate"] = _hex(LIGHT if use_dark else DARK)
        result["plate_opacity"] = opacity
        result["contrast"] = round(contrast(ink_lum, float(luminance(mixed))), 2)
    return result


def set_words(
    picture: Image.Image, words: list[str], scales: list[float] | None = None
) -> tuple[Image.Image, dict[str, Any]]:
    """The picture with the words set, and their placement (for the SVG);
    `scales`: the size of each line as a share of the largest."""
    picture = picture.convert("RGB")
    width, height = picture.size
    if scales is not None and len(scales) != len(words):
        raise ValueError("scales_mismatch")
    given = [
        (" ".join(line.split()), scale)
        for line, scale in zip(words, scales or [1.0] * len(words))
        if line.strip()
    ]
    words = [line for line, _ in given]
    if not words:
        return picture, {}
    if scales is not None:
        return _set_sized(picture, words, [scale for _, scale in given])
    # As many band lines as the words need at a size that fits such a band.
    count = len(words)
    while True:
        trial = fit(words, width * WIDTH_SHARE, band_height(height, count) * 0.92)
        if len(trial[1]) <= count or count >= MAX_LINES:
            break
        count += 1
    face = font(trial[0])
    share = WIDTH_SHARE
    if face is not None:
        share = max(face.getlength(line) for line in trial[1]) / width + 0.06
    top, bottom, busy = band(picture, count, share)
    size, lines = fit(words, width * WIDTH_SHARE, (bottom - top) * 0.92)
    face = font(size)
    if face is None:
        return picture, {"error": "font_missing"}
    step = size * LINE_HEIGHT
    ascent, descent = face.getmetrics()
    block = step * len(lines)
    start = (top + bottom) / 2 - block / 2
    baselines = [
        start + k * step + (step - (ascent + descent)) / 2 + ascent
        for k in range(len(lines))
    ]
    widest = max(face.getlength(line) for line in lines)
    pad = size * 0.35
    box = [
        max(0.0, width / 2 - widest / 2 - pad),
        max(0.0, start - pad * 0.4),
        min(float(width), width / 2 + widest / 2 + pad),
        min(float(height), start + block + pad * 0.4),
    ]
    region = np.asarray(picture)[
        int(box[1]) : max(int(box[3]), int(box[1]) + 1),
        int(box[0]) : max(int(box[2]), int(box[0]) + 1),
    ]
    placement = {
        "lines": lines,
        "size": size,
        "x": round(width / 2, 1),
        "baselines": [round(b, 1) for b in baselines],
        "box": [round(v, 1) for v in box],
        "band": [top, bottom],
        "band_detail": round(busy, 4),
        "missing": missing_glyphs(face, "".join(lines)),
        **ink(region),
    }
    return _drawn(picture, placement, [size] * len(lines)), placement


def _set_sized(
    picture: Image.Image, words: list[str], scales: list[float]
) -> tuple[Image.Image, dict[str, Any]]:
    """set_words for lines of several sizes, on a calm part of the picture."""
    width, height = picture.size
    place = calm_place(picture, words, scales)
    if place is None:
        return picture, {"error": "font_missing"}
    sizes, lines, _, cursor = place
    faces = [font(size) for size in sizes]
    start, baselines, widest = cursor, [], 0.0
    for face, size, line in zip(faces, sizes, lines):
        assert face is not None
        ascent, descent = face.getmetrics()
        step = size * LINE_HEIGHT
        baselines.append(round(cursor + (step - (ascent + descent)) / 2 + ascent, 1))
        widest = max(widest, face.getlength(line))
        cursor += step
    pad = max(sizes) * 0.35
    box = [
        round(max(0.0, width / 2 - widest / 2 - pad), 1),
        round(max(0.0, start - pad * 0.4), 1),
        round(min(float(width), width / 2 + widest / 2 + pad), 1),
        round(min(float(height), cursor + pad * 0.4), 1),
    ]
    region = np.asarray(picture)[
        int(box[1]) : int(box[3]) + 1, int(box[0]) : int(box[2]) + 1
    ]
    choice = ink(region)
    own = own_ink(picture, region)
    if own is not None:
        choice = {"fill": own[0], "contrast": own[1], "plate": None}
    first = faces[0]
    assert first is not None
    placement = {
        "lines": lines,
        "size": max(sizes),
        "sizes": sizes,
        "x": round(width / 2, 1),
        "baselines": baselines,
        "box": box,
        "missing": missing_glyphs(first, "".join(lines)),
        **choice,
    }
    return _drawn(picture, placement, sizes), placement


def _drawn(
    picture: Image.Image, placement: dict[str, Any], sizes: list[int]
) -> Image.Image:
    """The picture with the plate and the words of a placement."""
    choice, box, size = placement, placement["box"], placement["size"]
    canvas = picture.convert("RGBA")
    if choice["plate"]:
        overlay = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
        plate = tuple(int(choice["plate"][i : i + 2], 16) for i in (1, 3, 5))
        alpha = int(round(255 * float(choice["plate_opacity"])))
        ImageDraw.Draw(overlay).rounded_rectangle(
            box, radius=size * 0.3, fill=(*plate, alpha)
        )
        canvas = Image.alpha_composite(canvas, overlay)
    draw = ImageDraw.Draw(canvas)
    fill = tuple(int(choice["fill"][i : i + 2], 16) for i in (1, 3, 5))
    middle = picture.width / 2
    for line, baseline, own in zip(placement["lines"], placement["baselines"], sizes):
        draw.text((middle, baseline), line, font=font(own), fill=fill, anchor="ms")
    return canvas.convert("RGB")


def svg_elements(placement: dict[str, Any]) -> str:
    """The plate and the words of a placement as SVG elements (real text)."""
    from xml.sax.saxutils import escape, quoteattr

    if not placement.get("lines"):
        return ""
    parts: list[str] = []
    if placement.get("plate"):
        x0, y0, x1, y1 = placement["box"]
        parts.append(
            f'<rect x="{x0}" y="{y0}" width="{round(x1 - x0, 1)}" '
            f'height="{round(y1 - y0, 1)}" rx="{round(placement["size"] * 0.3, 1)}" '
            f'fill="{placement["plate"]}" '
            f'fill-opacity="{placement.get("plate_opacity", 1)}"/>'
        )
    sizes = placement.get("sizes") or [placement["size"]] * len(placement["lines"])
    for line, baseline, size in zip(placement["lines"], placement["baselines"], sizes):
        parts.append(
            f'<text x="{placement["x"]}" y="{baseline}" text-anchor="middle" '
            f'font-family={quoteattr(SVG_FONT)} font-weight="bold" '
            f'font-size="{size}" fill="{placement["fill"]}">'
            f"{escape(line)}</text>"
        )
    return '<g class="words">' + "".join(parts) + "</g>"
