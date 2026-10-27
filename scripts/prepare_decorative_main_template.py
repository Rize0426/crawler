"""Prepare reusable template assets and an offline proof from the supplied reference."""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont, ImageOps


ROOT = Path(__file__).resolve().parents[1]
SIZE = (1254, 1254)
BOXES = {
    "title": (145, 62, 1100, 245),
    "subtitle": (430, 262, 827, 329),
    "product": (110, 360, 1144, 1070),
    "material": (178, 1125, 253, 1175),
    "colors": (408, 1125, 759, 1175),
    "dimensions": (951, 1125, 1193, 1175),
}


def font_path(explicit: str | None) -> str:
    candidates = [
        explicit,
        "C:/Windows/Fonts/Noto Sans SC Bold (TrueType).otf",
        "C:/Windows/Fonts/msyhbd.ttc",
        "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
    ]
    for candidate in candidates:
        if candidate and Path(candidate).is_file():
            return candidate
    raise RuntimeError("Pass --font with a Chinese font file.")


def erase_value(image: Image.Image, box: tuple[int, int, int, int]) -> None:
    # Interpolate untouched rows to retain the footer's vertical background tint.
    left, top, right, bottom = box
    pixels = image.load()
    for x in range(left, right):
        upper, lower = pixels[x, top - 1], pixels[x, bottom]
        for y in range(top, bottom):
            ratio = (y - top + 1) / (bottom - top + 1)
            pixels[x, y] = tuple(
                round(a + (b - a) * ratio) for a, b in zip(upper, lower)
            )


def background_from_reference(reference: Image.Image) -> Image.Image:
    image = reference.copy()
    draw = ImageDraw.Draw(image)
    draw.rectangle((135, 52, 1105, 346), fill="white")
    draw.rectangle((110, 350, 1144, 1060), fill="white")
    pill_box = (400, 253, 857, 339)
    mask = Image.new("L", SIZE, 0)
    ImageDraw.Draw(mask).rounded_rectangle(pill_box, radius=43, fill=255)
    gradient = Image.new("RGB", SIZE, "white")
    gradient_draw = ImageDraw.Draw(gradient)
    for y in range(pill_box[1], pill_box[3] + 1):
        t = (y - pill_box[1]) / (pill_box[3] - pill_box[1])
        color = tuple(round(a + (b - a) * t) for a, b in zip((255, 220, 175), (255, 208, 145)))
        gradient_draw.line((pill_box[0], y, pill_box[2], y), fill=color)
    image.paste(gradient, (0, 0), mask)
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle(pill_box, radius=43, outline="#FFCC8B", width=3)
    for start, end in (((316, 307), (380, 299)), ((876, 299), (939, 307))):
        draw.line((start, end), fill="#FFA12C", width=13)
        for x, y in (start, end):
            draw.ellipse((x - 6, y - 6, x + 6, y + 6), fill="#FFA12C")
    for x in (286, 967):
        draw.ellipse((x - 12, 300, x + 12, 324), fill="#FFA12C")
    for box in ((175, 1117, 255, 1183), (405, 1117, 762, 1183), (950, 1117, 1196, 1183)):
        erase_value(image, box)
    return image


def fit_text(
    draw: ImageDraw.ImageDraw, text: str, box: tuple[int, int, int, int],
    font_file: str, maximum: int, stroke: int = 0,
) -> ImageFont.FreeTypeFont:
    for size in range(maximum, 9, -1):
        font = ImageFont.truetype(font_file, size)
        bounds = draw.textbbox((0, 0), text, font=font, stroke_width=stroke)
        if bounds[2] - bounds[0] <= box[2] - box[0] and bounds[3] - bounds[1] <= box[3] - box[1]:
            return font
    raise ValueError(f"Text does not fit: {text}")


def put_text(
    image: Image.Image, text: str, key: str, font_file: str, maximum: int,
    *, outlined: bool = False,
) -> dict:
    box = BOXES[key]
    draw = ImageDraw.Draw(image)
    font = fit_text(draw, text, box, font_file, maximum, 12 if outlined else 0)
    bounds = draw.textbbox((0, 0), text, font=font)
    x = (box[0] + box[2] - bounds[2] + bounds[0]) / 2 - bounds[0]
    y = (box[1] + box[3] - bounds[3] + bounds[1]) / 2 - bounds[1]
    if outlined:
        draw.text((x, y + 4), text, font=font, fill="#682900", stroke_width=12, stroke_fill="#FFD19B")
        draw.text((x, y), text, font=font, fill="#682900", stroke_width=10, stroke_fill="#FFA12C")
        draw.text((x, y), text, font=font, fill="#682900", stroke_width=6, stroke_fill="white")
    else:
        draw.text((x, y), text, font=font, fill="#6B2D06")
    return {"text": text, "font_size": font.size, "box": list(box)}


def make_preview(background: Image.Image, font_file: str, product: Path | None) -> tuple[Image.Image, dict]:
    image = background.copy()
    if product:
        with Image.open(product) as opened:
            source = ImageOps.exif_transpose(opened).convert("RGBA")
            white = Image.new("RGBA", source.size, "white")
            source = Image.alpha_composite(white, source).convert("RGB")
        box = BOXES["product"]
        source = ImageOps.contain(source, (box[2] - box[0], box[3] - box[1]), Image.Resampling.LANCZOS)
        image.paste(source, ((box[0] + box[2] - source.width) // 2, (box[1] + box[3] - source.height) // 2))
    # Proof values demonstrate layout only; they are not extracted product facts.
    values = {
        "title": "\u5c0f\u72d7\u5976\u916a\u6309\u538b\u6446\u4ef6" if product else "\u6cb3\u72f8\u5148\u76d6\u4e2a\u7ae0",
        "subtitle": "\u521b\u610f\u6309\u538b\u6446\u4ef6",
        "material": "PLA",
        "colors": "\u7126\u7cd6\u68d5/\u5976\u6cb9\u767d/\u756a\u8304\u7ea2/\u6df1\u5496",
        "dimensions": "\u7ea6 76\u00d766\u00d772 mm",
    }
    rendered = {
        key: put_text(image, text, key, font_file, 180 if key == "title" else 54 if key == "subtitle" else 30, outlined=key == "title")
        for key, text in values.items()
    }
    return image, rendered


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--reference", type=Path, required=True)
    parser.add_argument("--output", type=Path, default=ROOT / "resources" / "main-image-templates" / "orange-frame-v1")
    parser.add_argument("--sample-product", type=Path)
    parser.add_argument("--font")
    args = parser.parse_args()
    with Image.open(args.reference) as opened:
        reference = ImageOps.exif_transpose(opened).convert("RGB")
    if reference.size != SIZE:
        raise ValueError(f"Expected reference size {SIZE}, got {reference.size}")
    chosen_font = font_path(args.font)
    args.output.mkdir(parents=True, exist_ok=True)
    reference.save(args.output / "source-reference.png")
    background = background_from_reference(reference)
    background.save(args.output / "template-background.png")
    preview, rendered = make_preview(background, chosen_font, args.sample_product)
    preview.save(args.output / "preview-local-1254.png")
    preview.resize((480, 480), Image.Resampling.LANCZOS).save(args.output / "preview-local-480.jpg", quality=95)
    metadata = {
        "template_id": "orange-frame-v1",
        "asset_status": "prepared_not_integrated",
        "canvas_size": SIZE,
        "boxes": BOXES,
        "background_file": "template-background.png",
        "background_sha256": hashlib.sha256((args.output / "template-background.png").read_bytes()).hexdigest(),
        "title_style": {"fill": "#682900", "outline": ["#FFD19B", "#FFA12C", "#FFFFFF"], "maximum_font_px": 180},
        "defaults": {"material": "PLA", "subtitle": "\u521b\u610f\u6309\u538b\u6446\u4ef6"},
        "color_display_limit": 4,
        "dimension_order": ["length", "width", "height"],
        "dimension_unit": "mm",
        "proof": {
            "sample_product": str(args.sample_product.resolve()) if args.sample_product else None,
            "all_text_values_are_layout_examples": True,
            "font_used": chosen_font,
            "rendered": rendered,
        },
    }
    (args.output / "layout.json").write_text(json.dumps(metadata, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"output": str(args.output.resolve()), "canvas_size": SIZE, "status": "prepared_not_integrated"}))


if __name__ == "__main__":
    main()
