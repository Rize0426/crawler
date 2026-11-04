"""Deterministic orange-frame typography; no image service requests."""

from __future__ import annotations

import hashlib
import json
import math
from decimal import Decimal, InvalidOperation
from functools import lru_cache
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw, ImageFilter, ImageFont, ImageOps

ROOT = Path(__file__).resolve().parents[2] / "resources/main-image-templates/orange-frame-v1"
RENDERER_VERSION = "orange-frame-arc-v3"


@lru_cache(maxsize=4)
def _digest(path: Path, size: int, modified: int) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def template_fingerprint() -> dict[str, str]:
    return {
        "renderer": RENDERER_VERSION,
        **{
            name: _digest(path, path.stat().st_size, path.stat().st_mtime_ns)
            for name in ("layout.json", "template-background.png", "NotoSansSC-VF.ttf")
            for path in (ROOT / name,)
        },
    }


def _font(size: int) -> ImageFont.FreeTypeFont:
    font = ImageFont.truetype(str(ROOT / "NotoSansSC-VF.ttf"), size)
    font.set_variation_by_axes([700])
    return font


def _glyph(character: str, font: ImageFont.FreeTypeFont, *, outlined: bool) -> Image.Image:
    bbox = font.getbbox(character)
    pad = 24
    mask = Image.new("L", (max(1, bbox[2] - bbox[0]) + pad * 2, max(1, bbox[3] - bbox[1]) + pad * 2))
    ImageDraw.Draw(mask).text((pad - bbox[0], pad - bbox[1]), character, font=font, fill=255)
    # Preserve the font's antialiasing and small counters before the final downsample.
    result = Image.new("RGBA", mask.size)
    if outlined:
        for radius, color, offset in ((9, "#FFD09A", 3), (7, "#FF9F27", 0), (4, "#FFFFFF", 0)):
            layer = Image.new("RGBA", mask.size, color)
            layer.putalpha(mask.filter(ImageFilter.MaxFilter(radius * 2 + 1)))
            result.alpha_composite(layer, (0, offset))
    ink = Image.new("RGBA", mask.size)
    draw = ImageDraw.Draw(ink)
    for y in range(mask.height):
        t = y / max(1, mask.height - 1)
        color = tuple(round(a + (b - a) * t) for a, b in zip((83, 28, 0), (112, 42, 0)))
        draw.line((0, y, mask.width, y), fill=(*color, 255))
    ink.putalpha(mask)
    result.alpha_composite(ink)
    return result


def _arc(text: str, size: int, *, outlined: bool) -> Image.Image:
    font = _font(size)
    advance = size * (.98 if outlined else 1.02)
    text_width = font.getlength(text)
    width = math.ceil((len(text) + 3) * advance if outlined else text_width + size * 3)
    strip = Image.new("RGBA", (width, size * 4))
    for index, character in enumerate(text):
        if outlined:
            cx = width / 2 + (index - (len(text) - 1) / 2) * advance
            cy = size * 1.8
            relative = index / max(1, len(text) - 1) * 2 - 1 if len(text) > 1 else 0
        else:
            # Keep proportional Latin advances and a shared baseline before bending the line.
            left, top, right, bottom = font.getbbox(character)
            offset = font.getlength(text[:index + 1]) - font.getlength(character)
            center = offset + (left + right) / 2
            cx = (width - text_width) / 2 + center
            cy = size * 1.8 - font.getmetrics()[0] + (top + bottom) / 2
            relative = (2 * center / text_width - 1) if text_width else 0
        tile = _glyph(character, font, outlined=outlined).rotate(
            -relative * (11 if outlined else 3), Image.Resampling.BICUBIC, expand=True,
        )
        cy += relative * relative * size * (.18 if outlined else .07)
        strip.alpha_composite(tile, (round(cx - tile.width / 2), round(cy - tile.height / 2)))
    return strip.crop(strip.getbbox())


def _place_arc(canvas: Image.Image, text: str, box: list[int], *, outlined: bool) -> dict[str, Any]:
    if not text:
        return {"text": "", "rendered_box": None}
    low, high, selected = 20, 186 if outlined else 60, None
    while low <= high:
        size = (low + high) // 2
        strip = _arc(text, size, outlined=outlined)
        if strip.width <= box[2] - box[0] and strip.height <= box[3] - box[1]:
            selected = size, strip
            low = size + 1
        else:
            high = size - 1
    if selected is None:
        raise ValueError("主图标题过长，无法放入模板，请缩短后重试")
    size, strip = selected
    x, y = round((box[0] + box[2] - strip.width) / 2), round((box[1] + box[3] - strip.height) / 2)
    canvas.paste(strip, (x, y), strip)
    return {"text": text, "font_size": size, "rendered_box": [x, y, x + strip.width, y + strip.height]}


def _single_line(canvas: Image.Image, text: str, box: list[int], size: int) -> dict[str, Any]:
    draw = ImageDraw.Draw(canvas)
    font = _font(size)
    while text and draw.textlength(text, font=font) > box[2] - box[0] and size > 16:
        size -= 1
        font = _font(size)
    if draw.textlength(text, font=font) > box[2] - box[0]:
        raise ValueError("材质或尺寸文字过长，无法放入模板，请调整后重试")
    bbox = draw.textbbox((0, 0), text, font=font)
    x = (box[0] + box[2] - bbox[2] + bbox[0]) / 2 - bbox[0]
    y = (box[1] + box[3] - bbox[3] + bbox[1]) / 2 - bbox[1]
    draw.text((x, y), text, font=font, fill="#642600")
    return {"text": text, "font_size": size, "box": box}


def render_template(subject: Image.Image, fields: dict[str, Any]) -> tuple[Image.Image, dict[str, Any]]:
    layout = json.loads((ROOT / "layout.json").read_text(encoding="utf-8"))
    boxes = layout["boxes"]
    with Image.open(ROOT / layout["background_file"]) as background:
        canvas = background.convert("RGB")
    english = fields.get("language") == "en"
    if english:
        draw = ImageDraw.Draw(canvas)
        # Replace the three labels baked into the shared bitmap.
        for box, label in (
            ([60, 1118, 170, 1182], "Material"),
            ([289, 1118, 398, 1182], "Color"),
            ([790, 1118, 944, 1182], "Size"),
        ):
            draw.rounded_rectangle(box, radius=30, fill="#91420F")
            font = _font(22)
            draw.text(((box[0] + box[2]) / 2, (box[1] + box[3]) / 2), label, font=font, anchor="mm", fill="white")
    area = boxes["product"]
    product = ImageOps.contain(subject, (area[2] - area[0], area[3] - area[1]), Image.Resampling.LANCZOS)
    canvas.paste(product, ((area[0] + area[2] - product.width) // 2, (area[1] + area[3] - product.height) // 2))
    def text(key: str) -> str:
        return " ".join(str(fields.get(key) or "").split())
    title = _place_arc(canvas, text("main_image_title"), boxes["title"], outlined=not english)
    subtitle = _place_arc(canvas, text("main_image_subtitle"), boxes["subtitle"], outlined=False)
    colors = list(dict.fromkeys(str(value).strip() for value in fields.get("component_colors", []) if str(value).strip()))
    displayed = colors[:4]
    draw, font = ImageDraw.Draw(canvas), _font(30)
    while displayed and draw.textlength("/".join(displayed), font=font) > boxes["colors"][2] - boxes["colors"][0]:
        displayed.pop()
    values = fields.get("dimensions_mm") or []
    dimensions = ""
    if len(values) == 3 and all(value is not None and str(value).strip() for value in values):
        try:
            numbers = [Decimal(str(value)) for value in values]
        except InvalidOperation as error:
            raise ValueError("商品尺寸必须是大于零的有效毫米数值") from error
        if not all(value.is_finite() and value > 0 for value in numbers):
            raise ValueError("商品尺寸必须是大于零的有效毫米数值")
        dimensions = ("Approx. " if english else "约 ") + "×".join(format(value.normalize(), "f") for value in numbers) + " mm"
    footer = {
        "colors": _single_line(canvas, "/".join(displayed), boxes["colors"], 30),
        "material": _single_line(canvas, text("material"), boxes["material"], 30),
        "dimensions": _single_line(canvas, dimensions, boxes["dimensions"], 27),
    }
    from app.generation.crossborder import OUTPUT_SIZE as CROSSBORDER_SIZE

    output_size = CROSSBORDER_SIZE if english else (480, 480)
    return canvas.resize(output_size, Image.Resampling.LANCZOS), {
        "template": template_fingerprint(), "rendered_title": title, "rendered_subtitle": subtitle,
        "footer": footer, "colors_displayed": displayed, "colors_input": colors,
    }
