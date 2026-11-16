"""Independent, bounded local checks of printed product-name regions."""

from __future__ import annotations

import csv
import hashlib
from io import BytesIO, StringIO
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import unicodedata

from PIL import Image, ImageOps


TITLE_OCR_VERSION = "printed-title-ocr-v1"
TITLE_REVIEW_STATUSES = {"mismatch", "uncertain", "unavailable"}


def normalized_title(value: str) -> str:
    return re.sub(r"[\W_]+", "", unicodedata.normalize("NFKC", value)).casefold()


def _ocr_reading(output: bytes) -> tuple[str, float]:
    words = []
    for row in csv.DictReader(StringIO(output.decode("utf-8-sig")), delimiter="\t"):
        text = (row.get("text") or "").strip()
        try:
            confidence = float(row.get("conf", "-1"))
        except (TypeError, ValueError):
            continue
        if text and math.isfinite(confidence) and confidence >= 0:
            words.append((text, confidence))
    weight = sum(len(text) for text, _ in words)
    return (
        "".join(text for text, _ in words),
        sum(len(text) * confidence for text, confidence in words) / weight / 100 if weight else 0,
    )


def verify_printed_title(path: Path, bbox, selected_text: str) -> dict:
    """Check one native-resolution title crop, without another model request."""
    path = Path(path)
    result = {
        "version": TITLE_OCR_VERSION,
        "source_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        "selected_text": selected_text,
        "status": "unavailable",
        "readings": [],
    }
    executable = shutil.which("tesseract")
    if not executable:
        return {**result, "reason": "本地标题文字核验工具不可用，请对照原图确认商品名称"}
    with Image.open(path) as source:
        image = ImageOps.exif_transpose(source).convert("RGB")
        width, height = image.size
        left, top, right, bottom = bbox
        padding = max(3, round(height * (bottom - top) * .08))
        crop = image.crop((
            max(0, math.floor(left * width) - padding),
            max(0, math.floor(top * height) - padding),
            min(width, math.ceil(right * width) + padding),
            min(height, math.ceil(bottom * height) + padding),
        ))
        factor = min(3, max(1, 120 / crop.height), 2400 / crop.width)
        if factor > 1:
            crop = crop.resize(
                (round(crop.width * factor), round(crop.height * factor)), Image.Resampling.LANCZOS,
            )
        crop = ImageOps.expand(crop, border=12, fill="white")
        data = BytesIO()
        crop.save(data, format="PNG")
    wanted = normalized_title(selected_text)
    language = "chi_sim" if re.search(r"[\u3400-\u9fff]", selected_text) else "eng"
    try:
        process = subprocess.run(
            [executable, "stdin", "stdout", "-l", language, "--psm", "7", "tsv"],
            input=data.getvalue(), capture_output=True, timeout=8, check=True,
            env={**os.environ, "OMP_THREAD_LIMIT": "1"},
        )
        text, confidence = _ocr_reading(process.stdout)
    except (OSError, subprocess.SubprocessError, UnicodeError, csv.Error):
        return {**result, "reason": "本地标题文字核验未完成，请对照原图确认商品名称"}
    result["readings"].append({
        "text": text[:300], "confidence": round(confidence, 4), "page_segmentation": "7",
    })
    if wanted and wanted in normalized_title(text) and confidence >= .70:
        return {**result, "status": "matched"}
    return {
        **result,
        "status": "mismatch" if confidence >= .70 else "uncertain",
        "reason": "商品名称的模型识别与本地原图文字核验不一致或不清楚，请对照原图确认；未自动猜字",
    }


def title_review_pending(draft, template_key: str | None = None) -> bool:
    extraction = draft.form_data.get("_processing_extraction")
    verification = extraction.get("title_verification") if isinstance(extraction, dict) else None
    if not isinstance(verification, dict) or verification.get("status") not in TITLE_REVIEW_STATUSES:
        return False
    preparation = draft.form_data.get("_preparation")
    template_key = template_key or draft.form_data.get("publication_template") or (
        preparation.get("template_key") if isinstance(preparation, dict) else None
    )
    fields = (draft.title,) if template_key == "amazon-us-v1" else (draft.title, draft.main_image_title)
    return not all(
        field.value and (field.source == "manual" or field.confirmed)
        for field in fields
    )
