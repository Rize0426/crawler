"""Render five-, six-, and seven-character curved title proofs entirely offline."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter, ImageFont, ImageOps

from prepare_decorative_main_template import ROOT, SIZE, background_from_reference


FONT_CANDIDATES = (
    "C:/Windows/Fonts/NotoSansSC-VF.ttf",
    "C:/Windows/Fonts/Noto Sans SC Bold (TrueType).otf",
    "C:/Windows/Fonts/msyhbd.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
)
TITLE_BOX = (143, 53, 1104, 278)
SUBTITLE_BOX = (437, 267, 822, 324)
COLOR_BOX = (408, 1126, 760, 1175)
DIMENSION_BOX = (950, 1126, 1194, 1175)
FILL = "#642600"
SCALE = 480 / SIZE[0]


def choose_font(explicit: str | None) -> str:
    for raw in (explicit, *FONT_CANDIDATES):
        if raw and (path := Path(raw)).is_file():
            return str(path)
    raise RuntimeError("Pass --font with a Chinese font file.")


def load_font(path: str, size: int, *, heavy: bool = True) -> ImageFont.FreeTypeFont:
    font = ImageFont.truetype(path, size)
    try:
        axes = font.get_variation_axes()
    except OSError:
        axes = []
    if axes:
        font.set_variation_by_axes([min(axis["maximum"], 850 if heavy else 700) for axis in axes])
    return font


def round_mask(mask: Image.Image, radius: float) -> Image.Image:
    return mask.filter(ImageFilter.GaussianBlur(radius)).point(lambda value: 255 if value >= 128 else 0)


def grow(mask: Image.Image, radius: int) -> Image.Image:
    return mask.filter(ImageFilter.MaxFilter(radius * 2 + 1))


def glyph(character: str, font: ImageFont.FreeTypeFont, *, outlined: bool) -> Image.Image:
    scratch = Image.new("L", (font.size * 3, font.size * 3))
    draw = ImageDraw.Draw(scratch)
    bbox = draw.textbbox((0, 0), character, font=font)
    pad = 24
    width, height = bbox[2] - bbox[0], bbox[3] - bbox[1]
    mask = Image.new("L", (width + pad * 2, height + pad * 2))
    ImageDraw.Draw(mask).text(
        (pad - bbox[0], pad - bbox[1]), character, font=font,
        fill=255, stroke_width=0,
    )
    mask = round_mask(mask, 3.4 if outlined else 0.6)
    result = Image.new("RGBA", mask.size)
    if outlined:
        shadow = Image.new("RGBA", mask.size, "#FFD09A")
        shadow.putalpha(grow(mask, 12))
        result.alpha_composite(shadow, (0, 5))
        for radius, color in ((10, "#FF9F27"), (7, "#FFFFFF")):
            layer = Image.new("RGBA", mask.size, color)
            layer.putalpha(grow(mask, radius))
            result.alpha_composite(layer)
    ink = Image.new("RGBA", mask.size)
    ink_draw = ImageDraw.Draw(ink)
    for y in range(mask.height):
        t = y / max(1, mask.height - 1)
        color = tuple(round(a + (b - a) * t) for a, b in zip((83, 28, 0), (112, 42, 0)))
        ink_draw.line((0, y, mask.width, y), fill=(*color, 255))
    ink.putalpha(mask)
    result.alpha_composite(ink)
    return result


def arc_strip(text: str, path: str, size: int, *, outlined: bool) -> tuple[Image.Image, list[dict]]:
    font = load_font(path, size)
    advance = size * (0.98 if outlined else 1.02)
    width = math.ceil((len(text) + 3) * advance)
    strip = Image.new("RGBA", (width, size * 4))
    arc_depth = size * (0.18 if outlined else 0.07)
    max_rotation = 11 if outlined else 3
    records = []
    for index, character in enumerate(text):
        relative = (index / max(1, len(text) - 1)) * 2 - 1
        angle = -relative * max_rotation
        tile = glyph(character, font, outlined=outlined).rotate(
            angle, Image.Resampling.BICUBIC, expand=True,
        )
        cx = width / 2 + (index - (len(text) - 1) / 2) * advance
        cy = size * 1.8 + relative * relative * arc_depth
        strip.alpha_composite(tile, (round(cx - tile.width / 2), round(cy - tile.height / 2)))
        records.append({"character": character, "angle_degrees": round(angle, 2), "arc_offset": round(relative * relative * arc_depth, 2)})
    return strip.crop(strip.getbbox()), records


def place_arc(image: Image.Image, text: str, path: str, box: tuple[int, ...], *, outlined: bool) -> dict:
    max_size = 186 if outlined else 60
    width, height = box[2] - box[0], box[3] - box[1]
    # Fit at the layout level; characters retain their proportions.
    low, high, selected = 20, max_size, None
    while low <= high:
        size = (low + high) // 2
        strip, records = arc_strip(text, path, size, outlined=outlined)
        if strip.width <= width and strip.height <= height:
            selected = (size, strip, records)
            low = size + 1
        else:
            high = size - 1
    if selected is None:
        raise ValueError(f"Arc title does not fit: {text}")
    size, strip, records = selected
    x, y = round((box[0] + box[2] - strip.width) / 2), round((box[1] + box[3] - strip.height) / 2)
    image.paste(strip, (x, y), strip)
    return {
        "text": text, "font_size_at_1254": size,
        "rendered_box": [x, y, x + strip.width, y + strip.height],
        "safe_box": list(box), "characters": records,
    }


def font_comparison(reference: Image.Image, output: Path, path: str) -> None:
    fonts = [
        ("Noto Sans SC / weight 850", path),
        ("Microsoft YaHei Bold", "C:/Windows/Fonts/msyhbd.ttc"),
        ("HarmonyOS Sans SC Bold", "C:/Windows/Fonts/HarmonyOS_Sans_SC_Bold.ttf"),
    ]
    fonts = [(label, candidate) for label, candidate in fonts if Path(candidate).is_file()]
    sheet = Image.new("RGB", (976, 350), "#F1F2F3")
    draw = ImageDraw.Draw(sheet)
    label_font = load_font(path, 17, heavy=False)
    reference_tile = reference.crop((48, 18, 430, 130)).resize((458, 134), Image.Resampling.LANCZOS)
    sheet.paste(reference_tile, (12, 31))
    draw.text((12, 8), "Uploaded reference", font=label_font, fill="#222222")
    for index, (label, candidate) in enumerate(fonts, start=1):
        tile = Image.new("RGB", SIZE, "white")
        place_arc(tile, "\u6cb3\u72f8\u5148\u76d6\u4e2a\u7ae0", candidate, TITLE_BOX, outlined=True)
        tile = tile.crop((125, 47, 1123, 340)).resize((458, 134), Image.Resampling.LANCZOS)
        left, top = 12 + index % 2 * 488, 8 + index // 2 * 174
        draw.text((left, top), label, font=label_font, fill="#222222")
        sheet.paste(tile, (left, top + 23))
    sheet.save(output / "font-comparison.png")


def single_line(image: Image.Image, text: str, path: str, box: tuple[int, ...], size: int) -> dict:
    font = load_font(path, size, heavy=False)
    draw = ImageDraw.Draw(image)
    bbox = draw.textbbox((0, 0), text, font=font)
    if bbox[2] - bbox[0] > box[2] - box[0]:
        raise ValueError(f"Footer text overflow: {text}")
    x = (box[0] + box[2] - bbox[2] + bbox[0]) / 2 - bbox[0]
    y = (box[1] + box[3] - bbox[3] + bbox[1]) / 2 - bbox[1]
    draw.text((x, y), text, font=font, fill=FILL)
    return {"text": text, "font_size_at_480": round(size * SCALE, 2), "box": list(box)}


def fitting_colors(colors: list[str], path: str) -> tuple[list[str], list[str]]:
    selected = list(dict.fromkeys(value.strip() for value in colors if value.strip()))[:4]
    removed = []
    font = load_font(path, 30, heavy=False)
    draw = ImageDraw.Draw(Image.new("L", (1, 1)))
    while selected and draw.textlength("/".join(selected), font=font) > COLOR_BOX[2] - COLOR_BOX[0]:
        removed.insert(0, selected.pop())
    return selected, removed


def footer(image: Image.Image, path: str, colors: list[str]) -> dict:
    selected, removed = fitting_colors(colors, path)
    record = {
        "colors_input": colors,
        "colors_displayed": selected,
        "colors_omitted_for_width": removed,
        "colors": single_line(image, "/".join(selected), path, COLOR_BOX, 30),
        "dimensions": single_line(image, "\u7ea6 86\u00d766\u00d772 mm", path, DIMENSION_BOX, 27),
        "material": single_line(image, "PLA", path, (178, 1125, 253, 1175), 30),
    }
    return record


def save_proof(image: Image.Image, output: Path, stem: str) -> dict:
    image.save(output / f"{stem}-1254.png")
    small = image.resize((480, 480), Image.Resampling.LANCZOS)
    small.save(output / f"{stem}-480.png")
    small.save(output / f"{stem}-480.jpg", quality=95, subsampling=0)
    return {"png_480": f"{stem}-480.png", "jpeg_480": f"{stem}-480.jpg", "png_1254": f"{stem}-1254.png"}


def contact_sheet(reference: Image.Image, proofs: list[Image.Image], path: str, output: Path) -> None:
    sheet = Image.new("RGB", (1008, 1084), "#ECEFF0")
    font = load_font(path, 20, heavy=False)
    labels = [
        "\u4e0a\u4f20\u539f\u56fe / 480\u00d7480",
        "\u672c\u5730\u5f27\u5f62 / \u4e94\u5b57",
        "\u672c\u5730\u5f27\u5f62 / \u516d\u5b57",
        "\u672c\u5730\u5f27\u5f62 / \u4e03\u5b57",
    ]
    draw = ImageDraw.Draw(sheet)
    for index, (tile, label) in enumerate(zip([reference, *proofs], labels)):
        left = 16 + index % 2 * 496
        top = 12 + index // 2 * 536
        draw.text((left, top), label, font=font, fill="#242424")
        sheet.paste(tile.resize((480, 480), Image.Resampling.LANCZOS), (left, top + 32))
    sheet.save(output / "comparison-480.png")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--reference-480", type=Path, required=True)
    parser.add_argument("--reference-1254", type=Path, default=ROOT / "resources/main-image-templates/orange-frame-v1/source-reference.png")
    parser.add_argument("--output", type=Path, default=ROOT / "resources/main-image-templates/orange-frame-v1/curve-tests")
    parser.add_argument("--sample-product", type=Path)
    parser.add_argument("--font")
    args = parser.parse_args()
    path = choose_font(args.font)
    with Image.open(args.reference_480) as opened:
        reference_small = opened.convert("RGB")
    if reference_small.size != (480, 480):
        raise ValueError("The new reference must be 480x480.")
    with Image.open(args.reference_1254) as opened:
        background = background_from_reference(opened.convert("RGB"))
    args.output.mkdir(parents=True, exist_ok=True)
    reference_small.save(args.output / "uploaded-reference-480.png")
    background.save(args.output / "template-background.png")
    titles = [
        "\u6cb3\u72f8\u76d6\u4e2a\u7ae0",
        "\u6cb3\u72f8\u5148\u76d6\u4e2a\u7ae0",
        "\u6cb3\u72f8\u5148\u6765\u76d6\u4e2a\u7ae0",
    ]
    subtitle = "\u521b\u610f\u6309\u538b\u6446\u4ef6"
    colors = ["\u5976\u8336\u68d5", "\u5976\u6cb9\u767d", "\u756a\u8304\u7ea2", "\u6df1\u5496"]
    proof_records, images = [], []
    for title in titles:
        image = background.copy()
        record = {
            "character_count": len(title),
            "title": place_arc(image, title, path, TITLE_BOX, outlined=True),
            "subtitle": place_arc(image, subtitle, path, SUBTITLE_BOX, outlined=False),
            "footer": footer(image, path, colors),
        }
        record["files"] = save_proof(image, args.output, f"title-{len(title)}")
        proof_records.append(record)
        images.append(image)
    if args.sample_product:
        image = background.copy()
        with Image.open(args.sample_product) as opened:
            rgba = ImageOps.exif_transpose(opened).convert("RGBA")
            source = Image.alpha_composite(Image.new("RGBA", rgba.size, "white"), rgba).convert("RGB")
        subject = ImageOps.contain(source, (1034, 710), Image.Resampling.LANCZOS)
        image.paste(subject, ((1254 - subject.width) // 2, 360 + (710 - subject.height) // 2))
        place_arc(image, "\u5c0f\u72d7\u5976\u916a\u6446\u4ef6", path, TITLE_BOX, outlined=True)
        place_arc(image, subtitle, path, SUBTITLE_BOX, outlined=False)
        footer(image, path, colors)
        save_proof(image, args.output, "product-sample")
    long_colors = ["\u7126\u7cd6\u725b\u5976\u68d5", "\u5976\u6cb9\u7c73\u767d\u8272", "\u756a\u8304\u6a58\u7ea2\u8272", "\u6df1\u5de7\u514b\u529b\u5496\u8272"]
    long_image = images[1].copy()
    # Start from the clean footer so removed entries never leave old text behind.
    long_image.paste(background.crop((0, 1095, 1254, 1205)), (0, 1095))
    long_record = footer(long_image, path, long_colors)
    long_record["files"] = save_proof(long_image, args.output, "long-colors")
    contact_sheet(reference_small, images, path, args.output)
    font_comparison(reference_small, args.output, path)
    report = {
        "status": "offline_proof_not_integrated",
        "font": path,
        "renderer": "rounded_heavy_glyphs_with_individual_rotation_and_arc_baseline_v1",
        "reference_480_size": list(reference_small.size),
        "background_sha256": hashlib.sha256((args.output / "template-background.png").read_bytes()).hexdigest(),
        "changed_color": {"from": "\u7126\u7cd6\u68d5", "to": "\u5976\u8336\u68d5"},
        "changed_dimensions": {"from": "76x66x72 mm", "to": "86x66x72 mm"},
        "all_product_parameters_are_layout_examples": True,
        "proofs": proof_records,
        "long_color_test": long_record,
        "external_api_calls": 0,
    }
    (args.output / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"output": str(args.output.resolve()), "title_counts": [len(t) for t in titles], "long_colors_displayed": len(long_record["colors_displayed"]), "external_api_calls": 0}))


if __name__ == "__main__":
    main()
