"""Validate that generated feature art still depicts the user's product."""

from __future__ import annotations

import json
import math
import time
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw, ImageOps

from app.config import image_api_connection, vision_description_models
from app.generation.images import data_url
from app.http_client import HttpRequestError, http_json
from app.io_utils import save_json
from app.vision.contracts import VisionRateLimited
from app.vision.rate_limit import vision_request_slot

FEATURE_SLOT = "03_features_function"
MIN_SUBJECT_CONFIDENCE = 0.75


def _response_text(response: dict[str, Any]) -> str:
    direct = response.get("output_text")
    if isinstance(direct, str) and direct.strip():
        return direct.strip()
    for item in response.get("output", []):
        if not isinstance(item, dict):
            continue
        for content in item.get("content", []):
            if isinstance(content, dict) and content.get("type") in {"output_text", "text"}:
                text = content.get("text")
                if isinstance(text, str) and text.strip():
                    return text
    choices = response.get("choices")
    if isinstance(choices, list) and choices and isinstance(choices[0], dict):
        message = choices[0].get("message")
        if isinstance(message, dict) and isinstance(message.get("content"), str):
            return message["content"].strip()
    return ""


def _json_object(text: str) -> dict[str, Any]:
    value = text.strip()
    if value.startswith("```"):
        value = value.strip("`")
        if value.lstrip().startswith("json"):
            value = value.lstrip()[4:].lstrip()
    try:
        parsed = json.loads(value)
    except json.JSONDecodeError:
        start, end = value.find("{"), value.rfind("}")
        if start < 0 or end <= start:
            raise ValueError("主体校验模型未返回 JSON 对象")
        parsed = json.loads(value[start:end + 1])
    if not isinstance(parsed, dict):
        raise ValueError("主体校验结果必须是 JSON 对象")
    return parsed


def _reference_contact_sheet(paths: list[Path], output: Path) -> Path | None:
    valid = [path for path in paths if path.is_file()][:4]
    if not valid:
        return None
    tile = (360, 360)
    sheet = Image.new("RGB", (tile[0] * len(valid), tile[1] + 44), "white")
    draw = ImageDraw.Draw(sheet)
    for index, path in enumerate(valid):
        with Image.open(path) as source:
            image = ImageOps.contain(source.convert("RGB"), tile, Image.Resampling.LANCZOS)
        left = index * tile[0] + (tile[0] - image.width) // 2
        top = (tile[1] - image.height) // 2
        sheet.paste(image, (left, top))
        draw.text((index * tile[0] + 12, tile[1] + 12), f"Reference {index + 1}", fill="black")
    output.parent.mkdir(parents=True, exist_ok=True)
    sheet.save(output, format="JPEG", quality=88, optimize=True)
    return output


def _normalize(parsed: dict[str, Any], model: str, response: dict[str, Any]) -> dict[str, Any]:
    def score(name: str) -> float:
        try:
            value = float(parsed.get(name, 0))
            return max(0.0, min(1.0, value)) if math.isfinite(value) else 0.0
        except (TypeError, ValueError):
            return 0.0

    identity = score("identity_confidence")
    completeness = score("subject_completeness")
    # Booleans must be explicit JSON booleans. Strings such as "false" are not
    # trustworthy model output and must never turn a low-confidence result into a pass.
    reference_intrusion = parsed.get("reference_product_intrusion") is not False
    replaced = parsed.get("subject_replaced") is not False
    visible = parsed.get("target_subject_visible") is True
    confidence = min(identity, completeness)
    passed = bool(
        visible and not reference_intrusion and not replaced
        and identity >= MIN_SUBJECT_CONFIDENCE
        and completeness >= MIN_SUBJECT_CONFIDENCE
    )
    return {
        "available": True, "passed": passed, "model": model,
        "response_id": response.get("id"), "confidence": round(confidence, 4),
        "identity_confidence": round(identity, 4),
        "subject_completeness": round(completeness, 4),
        "target_subject_visible": visible,
        "reference_product_intrusion": reference_intrusion,
        "subject_replaced": replaced,
        "threshold": MIN_SUBJECT_CONFIDENCE,
        "reason": str(parsed.get("reason") or "视觉模型未提供理由")[:1000],
    }


def review_generated_feature_subject(
    *, original_image: Path, generated_image: Path, reference_images: list[Path],
    config: dict[str, str], destination: Path, generation_round: int,
) -> dict[str, Any]:
    """Strictly review feature image identity; uncertain results never auto-pass."""

    if not original_image.is_file() or not generated_image.is_file():
        audit = {
            "available": False, "passed": False, "confidence": 0.0,
            "reason": "主体校验缺少用户主图或生成图", "generation_round": generation_round,
        }
        save_json(destination, audit)
        return audit
    base_url, api_key = image_api_connection(config)
    if not base_url or not api_key:
        audit = {
            "available": False, "passed": False, "confidence": 0.0,
            "reason": "主体校验缺少视觉服务配置", "generation_round": generation_round,
        }
        save_json(destination, audit)
        return audit
    contact_sheet = _reference_contact_sheet(
        reference_images, destination.with_name(f"{destination.stem}.references.jpg"),
    )
    prompt = (
        "You are a strict product-identity reviewer. Image 1 is the user's original product and is the only identity source. "
        "Image 2 is the generated feature-layout image. The optional final contact sheet contains layout reference products that must not "
        "become the generated image's main product. Ignore background, copy, labels, typography, crop, and layout differences. Judge the "
        "physical product identity, silhouette, major parts, connections, assembly state, colors, and whether the complete target remains clearly "
        "visible. Reject uncertainty. Return exactly one JSON object with: target_subject_visible (boolean), identity_confidence (0..1), "
        "subject_completeness (0..1), reference_product_intrusion (boolean), subject_replaced (boolean), reason (short string)."
    )
    content: list[dict[str, Any]] = [
        {"type": "input_text", "text": prompt},
        {"type": "input_image", "image_url": data_url(original_image), "detail": "high"},
        {"type": "input_image", "image_url": data_url(generated_image), "detail": "high"},
    ]
    if contact_sheet is not None:
        content.append({"type": "input_image", "image_url": data_url(contact_sheet), "detail": "high"})
    attempts: list[dict[str, Any]] = []
    rate_limits: list[float] = []
    try:
        retry_count = min(3, max(0, int(config.get("AIHUB_VISION_RETRIES", "1"))))
    except (TypeError, ValueError):
        retry_count = 1
    try:
        timeout = min(900, max(30, int(config.get("AIHUB_VISION_TIMEOUT", "240"))))
    except (TypeError, ValueError):
        timeout = 240
    for model in vision_description_models(config):
        for retry_index in range(retry_count + 1):
            started = time.monotonic()
            try:
                with vision_request_slot("generated-feature-subject-review"):
                    response = http_json(
                        f"{base_url.rstrip('/')}/responses",
                        payload={"model": model, "input": [{"role": "user", "content": content}]},
                        api_key=api_key, timeout=timeout, retries=0,
                    )
                audit = _normalize(_json_object(_response_text(response)), model, response)
                attempts.append({
                    "model": model, "retry": retry_index, "ok": True,
                    "duration_seconds": round(time.monotonic() - started, 3),
                })
                audit.update({
                    "generation_round": generation_round,
                    "original_image": str(original_image.resolve()),
                    "generated_image": str(generated_image.resolve()),
                    "reference_images": [str(path.resolve()) for path in reference_images if path.is_file()],
                    "reference_contact_sheet": str(contact_sheet.resolve()) if contact_sheet else None,
                    "attempts": attempts,
                })
                save_json(destination, audit)
                return audit
            except HttpRequestError as error:
                attempts.append({
                    "model": model, "retry": retry_index, "ok": False,
                    "duration_seconds": round(time.monotonic() - started, 3),
                    "error": str(error)[:500],
                })
                if error.status_code == 429:
                    rate_limits.append(error.retry_after or 30.0)
            except VisionRateLimited:
                raise
            except Exception as error:
                attempts.append({
                    "model": model, "retry": retry_index, "ok": False,
                    "duration_seconds": round(time.monotonic() - started, 3),
                    "error": str(error)[:500],
                })
    if rate_limits and len(rate_limits) == len(attempts):
        raise VisionRateLimited("图三主体校验主备模型均被限流", retry_after=max(rate_limits))
    audit = {
        "available": False, "passed": False, "confidence": 0.0,
        "reason": "图三主体校验主备模型均失败", "generation_round": generation_round,
        "threshold": MIN_SUBJECT_CONFIDENCE, "attempts": attempts,
        "reference_images": [str(path.resolve()) for path in reference_images if path.is_file()],
    }
    save_json(destination, audit)
    return audit
