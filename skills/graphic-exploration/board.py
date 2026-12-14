#!/usr/bin/env python3
"""Deterministic comparison board for SVG graphic variants.

Input: a folder of ``*.svg`` variants plus a small JSON sidecar
(``{"titles": {"file.svg": "D1 harbour arch"}, "palette": [{"name": "Ink",
"hex": "#101418"}]}``). Output: ``board.html`` and a rendered ``board.png``
in the output directory. Each variant is drawn at 120, 64, 48, 32, 24 and
16 px, in a round crop and in a rounded square, on a light row and a dark
row, with the palette and a WCAG contrast ratio for text colours.

Rendering uses resvg (``resvg_py``, baked into the Work sandbox image by
infra/docker/install-python-svg.sh, same pin as requirements-dev.txt) and
Pillow for masks and composition. The helper is deterministic: same inputs,
same bytes. It refuses non-SVG input and any SVG carrying a remote
reference or a script.

Usage: python3 board.py VARIANTS_DIR META_JSON OUT_DIR [--safe-zone]
"""

from __future__ import annotations

import argparse
import json
import math
import re
import sys
from pathlib import Path
from typing import Any

SIZES = (120, 64, 48, 32, 24, 16)
LIGHT = (245, 246, 248)
DARK = (24, 26, 30)
MASK_ROUND = "round"
MASK_SQUARE = "square"
# iOS continuous corner radius is about 22.37% of the icon width.
IOS_RADIUS_FRACTION = 0.2237
# Android adaptive icon safe circle: central 66% of the canvas.
SAFE_CIRCLE_FRACTION = 0.66

FORBIDDEN = re.compile(
    r"<\s*script\b|javascript:|on[a-z]+\s*=|href\s*=\s*[\"']\s*(?!#)"
    r"|xlink:href\s*=\s*[\"']\s*(?!#)|<\s*(iframe|object|embed|use)\b|@import|url\(",
    re.IGNORECASE,
)
REMOTE = re.compile(r"(href|xlink:href)\s*=\s*[\"']\s*(?!#)([^\"']*)", re.IGNORECASE)


class BoardError(ValueError):
    pass


def _hex_to_rgb(value: str) -> tuple[int, int, int]:
    text = value.strip().lstrip("#")
    if len(text) == 3:
        text = "".join(c * 2 for c in text)
    if len(text) != 6 or any(c not in "0123456789abcdefABCDEF" for c in text):
        raise BoardError(f"invalid hex colour: {value!r}")
    return tuple(int(text[i : i + 2], 16) for i in (0, 2, 4))  # type: ignore[return-value]


def _luminance(rgb: tuple[int, int, int]) -> float:
    def channel(c: int) -> float:
        s = c / 255.0
        return s / 12.92 if s <= 0.04045 else ((s + 0.055) / 1.055) ** 2.4

    r, g, b = rgb
    return 0.2126 * channel(r) + 0.7152 * channel(g) + 0.0722 * channel(b)


def contrast_ratio(fg: str, bg: str) -> float:
    a, b = _luminance(_hex_to_rgb(fg)), _luminance(_hex_to_rgb(bg))
    lighter, darker = max(a, b), min(a, b)
    return (lighter + 0.05) / (darker + 0.05)


def validate_svg(text: str, name: str) -> None:
    if "<svg" not in text.lower():
        raise BoardError(f"{name}: not an SVG document")
    if FORBIDDEN.search(text):
        raise BoardError(f"{name}: remote reference or script refused")
    for match in REMOTE.finditer(text):
        target = match.group(2).strip()
        if target and not target.startswith("#"):
            raise BoardError(f"{name}: external reference refused: {target[:60]}")


def render_png(svg: str, size: int) -> bytes:
    import resvg_py

    return resvg_py.svg_to_bytes(svg_string=svg, width=size, height=size)


def _mask(size: int, kind: str) -> Any:
    from PIL import Image, ImageDraw

    mask = Image.new("L", (size, size), 0)
    draw = ImageDraw.Draw(mask)
    if kind == MASK_ROUND:
        draw.ellipse((0, 0, size - 1, size - 1), fill=255)
    else:
        radius = int(round(size * IOS_RADIUS_FRACTION))
        draw.rounded_rectangle((0, 0, size - 1, size - 1), radius=radius, fill=255)
    return mask


def _paste_variant(
    canvas: Any,
    svg: str,
    x: int,
    y: int,
    size: int,
    kind: str,
    bg: tuple[int, int, int],
) -> None:
    from PIL import Image

    tile = Image.new("RGB", (size, size), bg)
    icon = Image.open(__import__("io").BytesIO(render_png(svg, size))).convert("RGBA")
    tile.paste(icon, (0, 0), _mask(size, kind))
    canvas.paste(tile, (x, y))


def _safe_zone_overlay(canvas: Any, x: int, y: int, size: int) -> None:
    from PIL import ImageDraw

    draw = ImageDraw.Draw(canvas)
    inset = size * (1 - SAFE_CIRCLE_FRACTION) / 2
    draw.ellipse(
        (x + inset, y + inset, x + size - inset, y + size - inset),
        outline=(220, 40, 40),
        width=1,
    )


def build_board(
    variants: list[tuple[str, str]],
    meta: dict[str, Any],
    out_dir: Path,
    safe_zone: bool,
) -> tuple[Path, Path]:
    from PIL import Image

    out_dir.mkdir(parents=True, exist_ok=True)

    titles = meta.get("titles", {})
    palette = meta.get("palette", [])
    pad = 12
    label_width = 180
    cell = 120
    label_height = 24
    row_height = 2 * cell + 3 * pad
    header_height = 28
    palette_height = 48 if palette else 0
    width = label_width + len(SIZES) * 2 * (cell + pad) + pad
    height = (
        pad
        + header_height
        + len(variants) * (row_height + label_height + pad)
        + palette_height
        + pad
    )
    canvas = Image.new("RGB", (width, height), (255, 255, 255))
    from PIL import ImageDraw

    draw = ImageDraw.Draw(canvas)

    label_x = pad
    draw.text((label_x, pad + 4), "Variant", fill=(20, 20, 20))
    column = 0
    for size in SIZES:
        for kind in (MASK_ROUND, MASK_SQUARE):
            x = label_width + column * (cell + pad)
            draw.text(
                (x + 4, pad + 4),
                f"{size}px {kind}",
                fill=(20, 20, 20),
            )
            column += 1

    y = pad + header_height
    for name, svg in variants:
        title = str(titles.get(name, name))
        draw.text((label_x, y + 4), title, fill=(20, 20, 20))
        y += label_height
        for bg, bg_name in ((LIGHT, "light"), (DARK, "dark")):
            x = label_width
            for size in SIZES:
                for kind in (MASK_ROUND, MASK_SQUARE):
                    _paste_variant(canvas, svg, x, y, cell, kind, bg)
                    if safe_zone and size == max(SIZES):
                        _safe_zone_overlay(canvas, x, y, cell)
                    x += cell + pad
            y += 120 + pad
        y += pad

    if palette:
        x = pad
        for entry in palette:
            hex_value = str(entry.get("hex", ""))
            rgb = _hex_to_rgb(hex_value)
            draw.rectangle((x, y, x + 24, y + 24), fill=rgb, outline=(180, 180, 180))
            ratio_light = contrast_ratio(hex_value, "#FFFFFF")
            ratio_dark = contrast_ratio(hex_value, "#18181B")
            draw.text(
                (x + 30, y),
                f"{entry.get('name', '')} {hex_value}  white {ratio_light:.2f}:1  dark {ratio_dark:.2f}:1",
                fill=(20, 20, 20),
            )
            x += 360

    html = _html(variants, titles, palette, safe_zone)
    html_path = out_dir / "board.html"
    png_path = out_dir / "board.png"
    html_path.write_text(html, encoding="utf-8")
    canvas.save(png_path)
    return html_path, png_path


def _html(
    variants: list[tuple[str, str]],
    titles: dict[str, str],
    palette: list[dict[str, str]],
    safe_zone: bool,
) -> str:
    import base64
    import html as html_mod

    cells = []
    for name, svg in variants:
        encoded = base64.b64encode(render_png(svg, 120)).decode()
        label = html_mod.escape(str(titles.get(name, name)))
        cells.append(
            f'<figure><img alt="{label}" src="data:image/png;base64,{encoded}">'
            f"<figcaption>{label}</figcaption></figure>"
        )
    swatches = []
    for entry in palette:
        hex_value = html_mod.escape(str(entry.get("hex", "")))
        name = html_mod.escape(str(entry.get("name", "")))
        ratio = contrast_ratio(str(entry.get("hex", "#000000")), "#FFFFFF")
        swatches.append(
            f'<span class="swatch" style="background:{hex_value}"></span>'
            f"{name} {hex_value} (vs white {ratio:.2f}:1)"
        )
    sizes = "".join(f"<li>{s}px</li>" for s in SIZES)
    return (
        "<!doctype html><html><head><meta charset='utf-8'>"
        "<title>Graphic board</title><style>"
        "body{font-family:sans-serif;margin:16px}"
        ".row{display:flex;gap:16px}.light{background:#f5f6f8}.dark{background:#18181b;color:#eee}"
        "figure{margin:0;text-align:center}figcaption{font-size:12px}"
        ".swatch{display:inline-block;width:14px;height:14px;border:1px solid #999}"
        "</style></head><body>"
        f"<h1>Graphic exploration board</h1>"
        f"<p>Sizes: <ul>{sizes}</ul>Round crop and iOS rounded square, light and dark rows"
        f"{' with Android safe-zone overlay' if safe_zone else ''}.</p>"
        f'<div class="row light">{"".join(cells)}</div>'
        f'<div class="row dark">{"".join(cells)}</div>'
        f"<p>{' '.join(swatches)}</p></body></html>"
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Render an SVG variant comparison board."
    )
    parser.add_argument("variants_dir", type=Path)
    parser.add_argument("meta_json", type=Path)
    parser.add_argument("out_dir", type=Path)
    parser.add_argument("--safe-zone", action="store_true")
    args = parser.parse_args(argv)
    if not args.variants_dir.is_dir():
        raise BoardError(f"not a directory: {args.variants_dir}")
    meta = json.loads(args.meta_json.read_text(encoding="utf-8"))
    if not isinstance(meta, dict):
        raise BoardError("meta JSON must be an object")
    variants: list[tuple[str, str]] = []
    for path in sorted(args.variants_dir.iterdir()):
        if path.suffix.lower() != ".svg":
            raise BoardError(f"refusing non-SVG input: {path.name}")
        text = path.read_text(encoding="utf-8")
        validate_svg(text, path.name)
        variants.append((path.name, text))
    if not variants:
        raise BoardError("no SVG variants found")
    args.out_dir.mkdir(parents=True, exist_ok=True)
    html_path, png_path = build_board(variants, meta, args.out_dir, args.safe_zone)
    print(f"wrote {html_path} and {png_path}")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except BoardError as error:
        print(f"board error: {error}", file=sys.stderr)
        sys.exit(2)
