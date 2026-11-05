"""English-only typography for the Miaoshou cross-border main image."""

from __future__ import annotations

import json
from decimal import Decimal, InvalidOperation
from functools import lru_cache
from typing import Any

from PIL import Image, ImageDraw, ImageFont, ImageOps

from app.generation.main_template import ROOT, template_fingerprint

RENDERER_VERSION = "orange-frame-en-v2"
TITLE_BOX = [143, 65, 1104, 241]
SUBTITLE_BOX = [260, 273, 994, 329]
FOOTER_BOXES = {
    "material": [80, 1140, 300, 1190],
    "colors": [340, 1140, 746, 1190],
    "dimensions": [790, 1140, 1174, 1190],
}


@lru_cache(maxsize=128)
def _font(size: int, weight: int) -> ImageFont.FreeTypeFont:
    font = ImageFont.truetype(str(ROOT / "NotoSansSC-VF.ttf"), size)
    font.set_variation_by_axes([weight])
    return font


def _place_text(
    canvas: Image.Image, text: str, box: list[int], *,
    maximum_size: int, minimum_size: int, weight: int = 700,
    color: str = "#642600",
) -> dict[str, Any]:
    """Fit one or two balanced lines at word boundaries, never stretch or truncate."""

    text = " ".join(text.split())
    metadata: dict[str, Any] = {"text": text, "box": box, "rendered_box": None, "lines": []}
    if not text:
        return metadata
    draw = ImageDraw.Draw(canvas)
    words = text.split()
    candidates = [[text], *[[" ".join(words[:index]), " ".join(words[index:])]
                            for index in range(1, len(words))]]
    width, height = box[2] - box[0], box[3] - box[1]
    for size in range(maximum_size, minimum_size - 1, -1):
        font = _font(size, weight)
        # Shared line metrics keep capitals, punctuation and descenders aligned.
        metrics = draw.textbbox((0, 0), "Ag", font=font)
        line_height = metrics[3] - metrics[1]
        gap = max(4, round(size * .15))
        fitting = []
        for lines in candidates:
            bounds = [draw.textbbox((0, 0), line, font=font) for line in lines]
            widths = [max(draw.textlength(line, font=font), bound[2] - bound[0])
                      for line, bound in zip(lines, bounds)]
            row_heights = [max(line_height, bound[3] - bound[1]) for bound in bounds]
            total_height = sum(row_heights) + gap * (len(lines) - 1)
            if max(widths) <= width and total_height <= height:
                fitting.append((len(lines), max(widths) - min(widths), lines, bounds, row_heights))
        if not fitting:
            continue
        _, _, lines, bounds, row_heights = min(fitting, key=lambda item: item[:2])
        y = box[1] + (height - sum(row_heights) - gap * (len(lines) - 1)) / 2
        rendered = []
        for line, bound, row_height in zip(lines, bounds, row_heights):
            x = (box[0] + box[2] - bound[2] + bound[0]) / 2
            top = y + (row_height - (bound[3] - bound[1])) / 2
            draw.text((x - bound[0], top - bound[1]), line, font=font, fill=color)
            rendered.append([x, top, x + bound[2] - bound[0], top + bound[3] - bound[1]])
            y += row_height + gap
        return {
            **metadata, "font_size": size, "lines": lines,
            "rendered_box": [min(item[0] for item in rendered), min(item[1] for item in rendered),
                             max(item[2] for item in rendered), max(item[3] for item in rendered)],
        }
    raise ValueError("English main-image text is too long for the template; shorten it and retry.")


def render_crossborder_template(
    subject: Image.Image, fields: dict[str, Any],
) -> tuple[Image.Image, dict[str, Any]]:
    layout = json.loads((ROOT / "layout.json").read_text(encoding="utf-8"))
    with Image.open(ROOT / layout["background_file"]) as background:
        canvas = background.convert("RGB")
    draw = ImageDraw.Draw(canvas)
    # Only this English canvas replaces the narrow badge and baked-in Chinese footer.
    draw.rectangle((250, 244, 1004, 348), fill="white")
    draw.rounded_rectangle((220, 261, 1034, 341), radius=40, fill="#FFD69F", outline="#FFC887", width=2)
    draw.rounded_rectangle((50, 1103, 1204, 1193), radius=44, fill="#FFF3E3")
    for x in (319, 768):
        draw.line((x, 1117, x, 1182), fill="#DDBB98", width=2)

    area = layout["boxes"]["product"]
    product = ImageOps.contain(subject, (area[2] - area[0], area[3] - area[1]), Image.Resampling.LANCZOS)
    canvas.paste(product, ((area[0] + area[2] - product.width) // 2, (area[1] + area[3] - product.height) // 2))

    def text(key: str) -> str:
        return " ".join(str(fields.get(key) or "").split())

    title = _place_text(canvas, text("main_image_title"), TITLE_BOX, maximum_size=112, minimum_size=32)
    subtitle = _place_text(canvas, text("main_image_subtitle"), SUBTITLE_BOX,
                           maximum_size=44, minimum_size=22, weight=500)
    colors = list(dict.fromkeys(str(value).strip() for value in fields.get("component_colors", []) if str(value).strip()))
    displayed = colors[:layout.get("color_display_limit", 4)]
    dimensions = ""
    values = fields.get("dimensions_mm") or []
    if len(values) == 3 and all(value is not None and str(value).strip() for value in values):
        try:
            numbers = [Decimal(str(value)) for value in values]
        except InvalidOperation as error:
            raise ValueError("商品尺寸必须是大于零的有效毫米数值") from error
        if not all(value.is_finite() and value > 0 for value in numbers):
            raise ValueError("商品尺寸必须是大于零的有效毫米数值")
        dimensions = "Approx. " + "×".join(format(value.normalize(), "f") for value in numbers) + " mm"

    footer = {}
    for key, label, value in (
        ("material", "Material", text("material")),
        ("colors", "Color", " / ".join(displayed)),
        ("dimensions", "Size", dimensions),
    ):
        box = FOOTER_BOXES[key]
        label_metadata = _place_text(canvas, label, [box[0], 1109, box[2], 1136],
                                     maximum_size=23, minimum_size=23, weight=500, color="#91420F")
        footer[key] = _place_text(canvas, value, box, maximum_size=34, minimum_size=18, weight=600)
        footer[key]["label"] = label_metadata

    from app.generation.crossborder import OUTPUT_SIZE

    return canvas.resize(OUTPUT_SIZE, Image.Resampling.LANCZOS), {
        "template": template_fingerprint("en"), "rendered_title": title, "rendered_subtitle": subtitle,
        "footer": footer, "colors_displayed": displayed, "colors_input": colors,
    }
