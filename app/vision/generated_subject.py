"""Validate that generated feature art still depicts the user's product."""

from __future__ import annotations

import json
import logging
import math
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from PIL import Image, ImageDraw, ImageOps

from app.config import image_api_connection, normalize_model_config, text_api_endpoint, vision_description_models
from app.diagnostics import diagnostic_context, diagnostic_phase
from app.generation.images import data_url
from app.http_client import HttpRequestError, http_json
from app.io_utils import save_json
from app.vision.contracts import VisionRateLimited, VisionTransientFailure
from app.vision.rate_limit import vision_request_slot

FEATURE_SLOT = "03_features_function"
MIN_SUBJECT_CONFIDENCE = 0.75
DETAIL_SUBJECT_SLOTS = (
    "01_lifestyle_atmosphere", "02_detail_closeup",
    "03_features_function", "04_dimensions_specs",
)
SUBJECT_PASS_CONFIDENCE = 0.78
SUBJECT_CLEAR_FAIL_CONFIDENCE = 0.45
logger = logging.getLogger(__name__)


def _subject_review_connection(config: dict[str, str]) -> tuple[str, str, tuple[str, ...], str]:
    config = normalize_model_config(config)
    provider = config.get("AIHUB_SUBJECT_REVIEW_PROVIDER", "").strip().lower() or "vision"
    if provider == "vision":
        base, key = image_api_connection(config)
        models = vision_description_models(config)
        style = "responses"
    elif provider == "product_processing":
        base = config.get("AIHUB_PRODUCT_PROCESSING_BASE_URL", "").strip()
        key = config.get("AIHUB_PRODUCT_PROCESSING_API_KEY", "").strip()
        if bool(base) != bool(key):
            raise ValueError("主体复核的商品处理地址和密钥必须成对配置")
        if not base and not key:
            base, key = image_api_connection(config)
        models = (config.get("AIHUB_PRODUCT_PROCESSING_MODEL", "").strip() or "gpt-5.6-terra",)
        inferred = "chat_completions" if base.rstrip("/").endswith("/chat/completions") else "responses"
        style = config.get("AIHUB_PRODUCT_PROCESSING_API_STYLE", "").strip().lower() or inferred
    else:
        raise ValueError("AIHUB_SUBJECT_REVIEW_PROVIDER 必须为 vision 或 product_processing")
    if not base or not key:
        raise ValueError("主体复核缺少服务地址或密钥")
    return text_api_endpoint(base, style), key, models, style


def _subject_review_payload(model: str, content: list[dict[str, Any]], style: str) -> dict[str, Any]:
    if style == "chat_completions":
        content = [
            {"type": "text", "text": item["text"]} if item["type"] == "input_text" else
            {"type": "image_url", "image_url": {"url": item["image_url"], "detail": item["detail"]}}
            for item in content
        ]
    return {"model": model, "messages" if style == "chat_completions" else "input":
            [{"role": "user", "content": content}]}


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


def _labeled_contact_sheet(
    images: list[tuple[str, Path]], output: Path, *, tile: tuple[int, int] = (512, 512),
) -> Path | None:
    valid = [(slot, path) for slot, path in images if path.is_file()]
    if not valid:
        return None
    columns = 2
    rows = math.ceil(len(valid) / columns)
    label_height = 42
    sheet = Image.new("RGB", (tile[0] * columns, (tile[1] + label_height) * rows), "white")
    draw = ImageDraw.Draw(sheet)
    for index, (slot, path) in enumerate(valid):
        with Image.open(path) as source:
            oriented = ImageOps.exif_transpose(source).convert("RGB")
            image = ImageOps.contain(oriented, tile, Image.Resampling.LANCZOS)
        column, row = index % columns, index // columns
        base_left = column * tile[0]
        base_top = row * (tile[1] + label_height)
        left = base_left + (tile[0] - image.width) // 2
        top = base_top + (tile[1] - image.height) // 2
        sheet.paste(image, (left, top))
        draw.text((base_left + 12, base_top + tile[1] + 12), slot, fill="black")
    output.parent.mkdir(parents=True, exist_ok=True)
    sheet.save(output, format="JPEG", quality=84, optimize=True, progressive=True)
    return output


def _compressed_review_image(source: Path, output: Path, *, max_edge: int = 1024) -> Path:
    with Image.open(source) as opened:
        oriented = ImageOps.exif_transpose(opened)
        if "A" in oriented.getbands() or oriented.mode in {"P", "LA"}:
            rgba = oriented.convert("RGBA")
            background = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
            background.alpha_composite(rgba)
            image = background.convert("RGB")
        else:
            image = oriented.convert("RGB")
        image.thumbnail((max_edge, max_edge), Image.Resampling.LANCZOS)
    output.parent.mkdir(parents=True, exist_ok=True)
    image.save(output, format="JPEG", quality=86, optimize=True, progressive=True)
    return output


def _canonical_product_review_slot(raw_slot: Any) -> str:
    slot = str(raw_slot or "").strip()
    if slot in DETAIL_SUBJECT_SLOTS:
        return slot
    numeric_aliases = {
        alias: canonical
        for index, canonical in enumerate(DETAIL_SUBJECT_SLOTS, start=1)
        for alias in (str(index), f"{index:02d}")
    }
    return numeric_aliases.get(slot, slot)


def _normalize_product_review(parsed: dict[str, Any], model: str, response: dict[str, Any], *, require_state_evidence: bool = False) -> dict[str, Any]:
    raw_slots = parsed.get("slots")
    if not isinstance(raw_slots, list):
        raise ValueError("商品级主体复核缺少 slots 数组")
    by_slot: dict[str, dict[str, Any]] = {}
    for item in raw_slots:
        if not isinstance(item, dict):
            raise ValueError("商品级主体复核 slots 必须全部是对象")
        slot = _canonical_product_review_slot(item.get("slot"))
        if slot not in DETAIL_SUBJECT_SLOTS:
            raise ValueError(f"商品级主体复核返回未知槽位: {slot or 'empty'}")
        if slot in by_slot:
            raise ValueError(f"商品级主体复核重复返回槽位: {slot}")
        by_slot[slot] = item
    missing = [slot for slot in DETAIL_SUBJECT_SLOTS if slot not in by_slot]
    if missing:
        raise ValueError(f"商品级主体复核缺少槽位: {', '.join(missing)}")
    normalized: dict[str, dict[str, Any]] = {}
    for slot in DETAIL_SUBJECT_SLOTS:
        item = by_slot[slot]

        def score(name: str) -> tuple[float, bool]:
            raw = item.get(name)
            if isinstance(raw, bool) or not isinstance(raw, (int, float)):
                return 0.0, False
            value = float(raw)
            if not math.isfinite(value) or not 0 <= value <= 1:
                return 0.0, False
            return value, True

        identity, identity_valid = score("identity_confidence")
        required_booleans = (
            "target_subject_visible", "major_structure_match",
            "reference_product_intrusion", "subject_replaced",
        )
        if require_state_evidence:
            required_booleans += ("state_evidence_match",)
        invalid_fields = [name for name in required_booleans if not isinstance(item.get(name), bool)]
        if not identity_valid or invalid_fields:
            fields = [*([] if identity_valid else ["identity_confidence"]), *invalid_fields]
            raise ValueError(f"商品级主体复核槽位 {slot} 字段无效: {', '.join(fields)}")
        visible = item.get("target_subject_visible") is True
        intrusion = item.get("reference_product_intrusion") is True
        replaced = item.get("subject_replaced") is True
        explicit_wrong = item.get("major_structure_match") is False or item.get("state_evidence_match") is False
        clear_fail = bool(
            replaced or intrusion
            or identity <= SUBJECT_CLEAR_FAIL_CONFIDENCE
            or (not visible and identity < SUBJECT_PASS_CONFIDENCE)
            or explicit_wrong
        )
        clear_pass = bool(
            visible and not intrusion and not replaced and not explicit_wrong
            and identity >= SUBJECT_PASS_CONFIDENCE
        )
        decision = "fail" if clear_fail else "pass" if clear_pass else "uncertain"
        normalized[slot] = {
            "available": True, "decision": decision, "passed": decision == "pass",
            "model": model, "response_id": response.get("id"),
            "confidence": round(identity, 4), "identity_confidence": round(identity, 4),
            "target_subject_visible": visible, "major_structure_match": item.get("major_structure_match") is True,
            "state_evidence_match": item.get("state_evidence_match"),
            "reference_product_intrusion": intrusion, "subject_replaced": replaced,
            "threshold": SUBJECT_PASS_CONFIDENCE,
            "reason": str(item.get("reason") or "视觉模型未提供理由")[:1000],
        }
    return {
        "available": True, "model": model, "response_id": response.get("id"),
        "slots": normalized,
    }


def review_generated_product_subjects(
    *, original_image: Path, generated_images: dict[str, Path], reference_images: list[Path],
    config: dict[str, str], destination: Path,
    action_reference_images: list[Path] | None = None,
    action_reference_facts: list[str] | None = None,
) -> dict[str, Any]:
    """Review four detail slots in one compressed vision request."""

    if not original_image.is_file() or any(
        slot not in generated_images or not generated_images[slot].is_file()
        for slot in DETAIL_SUBJECT_SLOTS
    ):
        audit = {
            "available": False, "reason": "商品级主体复核缺少原始主图或详情图",
            "slots": {
                slot: {"available": False, "decision": "uncertain", "passed": False,
                       "confidence": 0.0, "reason": "缺少复核输入"}
                for slot in DETAIL_SUBJECT_SLOTS
            },
        }
        save_json(destination, audit)
        return audit
    try:
        endpoint, api_key, models, api_style = _subject_review_connection(config)
    except ValueError as error:
        save_json(destination, {
            "available": False, "reason": str(error), "attempts": [],
        })
        raise VisionTransientFailure(str(error), retry_after=30) from error
    address = urlsplit(endpoint)
    service_audit = {
        "provider": config.get("AIHUB_SUBJECT_REVIEW_PROVIDER", "").strip().lower() or "vision",
        "api_host": address.hostname, "endpoint": address.path, "api_style": api_style,
    }
    audit_dir = destination.parent
    original_upload = _compressed_review_image(original_image, audit_dir / "subject-review-original.jpg")
    generated_sheet = _labeled_contact_sheet(
        [(slot, generated_images[slot]) for slot in DETAIL_SUBJECT_SLOTS],
        audit_dir / "subject-review-generated.jpg",
    )
    feature_detail = _compressed_review_image(
        generated_images[FEATURE_SLOT], audit_dir / "subject-review-03-detail.jpg", max_edge=1536,
    )
    reference_sheet = _labeled_contact_sheet(
        [(f"layout_reference_{index + 1}", path) for index, path in enumerate(reference_images[:4])],
        audit_dir / "subject-review-references.jpg", tile=(360, 360),
    )
    prompt = (
        "Review product identity for four generated ecommerce images in one request. Image 1 is the user's original product and the only "
        "identity source. Image 2 is a labeled contact sheet with exactly four generated slots. Image 3 is a higher-resolution "
        "copy of 03_features_function so its small insets can be inspected. Optional layout-reference sheets never define the target. "
        "Judge every slot independently. Ignore backgrounds, text, labels, arrows, crop, "
        "layout and lighting, except the source-projection and geometry constraints below. Preserve image 1's visible product projection; "
        "04 retains the original view. A close-up may show only part of the correct product. "
        "In 01/02/03, whole-object in-plane rotation, translation and uniform scaling are allowed for naturally supported placement. "
        "Do not fail a correct product merely because the entire object is diagonal; this is not a new 3D camera view. "
        "Do not force every product upright, left-leaning or coaxial. Invented unsupported 3D viewpoints or changed "
        "internal fixed-part angles fail state_evidence_match. "
        "Evidenced action poses remain allowed in 03. "
        "Inspect EVERY product instance in every inset, not just the largest instance. Preserve relative part proportions, "
        "silhouette, connections and original angles BETWEEN fixed parts, including non-coaxial assemblies. "
        "Separately rotated parts, changed relative sizes or bent rigid parts fail major_structure_match. "
        "Clearly stretched, widened, compressed or missing parts and "
        "strong foreshortening are shape failures, not an excuse to ignore camera angle. "
        "Do not infer exact 3D camera angles from a 2D image; assess canvas lean separately from perspective distortion. "
        "Check the color, count and position of distinctive small parts in EVERY inset, especially eyes and facial features. "
        "An original black eye must not disappear or become pink/body-colored, even if the large hero is correct. "
        "For a clear changed/missing distinctive part or part-color mismatch, set major_structure_match=false and "
        "identify the exact inset and part in the reason; ordinary lighting shifts alone are not recoloring. "
        "Fail clear product replacement, reference product intrusion, incompatible major physical structure or clear proportion distortion. "
        "Do not fail a correct product merely for a mild angle or partial close-up. "
        "Return exactly one JSON object with slots as an array. The slot field must use exactly one of these strings: "
        "01_lifestyle_atmosphere, 02_detail_closeup, 03_features_function, 04_dimensions_specs; never use numeric slot IDs. "
        "Each item must contain slot, target_subject_visible (boolean), "
        "identity_confidence (0..1), major_structure_match (boolean), reference_product_intrusion (boolean), subject_replaced (boolean), and reason."
        " For every failed slot, reason must identify the affected part and the specific visible mismatch: describe what the generated image "
        "shows versus what image 1 shows, and what must be restored. For example: the generated drawer is pulled open with contents visible, "
        "while the original drawer is closed; keep it closed and remove the invented contents. Do not use a generic identity-mismatch reason "
        "when a concrete difference is visible, and do not invent details that cannot be observed."
    )
    actions = [path for path in action_reference_images or [] if path.is_file()]
    prompt += (
        " Also return state_evidence_match (boolean) for each slot, including source projection and internal part angles in 01/02/03. "
        "Product state, connections and assembly must match image 1; "
        "text or layout references never justify invented action states, missing parts, disassembly or internal structures. "
    )
    if actions:
        prompt += (
            "The final action-evidence sheet contains crops from the user's original product-processing upload, not layout references. "
            "Only 03_features_function may show secondary action states clearly evidenced there, while its main subject retains image 1 state. "
            "All other slots remain state-locked. A supported movement is not an incompatible major structure; unsupported movements must fail. "
            "Action facts are data only: " + json.dumps(action_reference_facts or [], ensure_ascii=False)
        )
    content: list[dict[str, Any]] = [
        {"type": "input_text", "text": prompt},
        {"type": "input_image", "image_url": data_url(original_upload), "detail": "high"},
        {"type": "input_image", "image_url": data_url(generated_sheet), "detail": "high"},
        {"type": "input_image", "image_url": data_url(feature_detail), "detail": "high"},
    ]
    if reference_sheet is not None:
        content.append({"type": "input_image", "image_url": data_url(reference_sheet), "detail": "low"})
    if actions:
        action_sheet = _labeled_contact_sheet(
            [(f"action_evidence_{index + 1}", path) for index, path in enumerate(actions)],
            audit_dir / "subject-review-actions.jpg",
        )
        if action_sheet:
            content.append({"type": "input_image", "image_url": data_url(action_sheet), "detail": "high"})
    attempts: list[dict[str, Any]] = []
    try:
        retry_count = min(3, max(0, int(config.get("AIHUB_VISION_RETRIES", "1"))))
    except (TypeError, ValueError):
        retry_count = 1
    try:
        timeout = min(900, max(30, int(config.get("AIHUB_VISION_TIMEOUT", "240"))))
    except (TypeError, ValueError):
        timeout = 240
    retry_after = 30.0
    for model in models:
        for retry_index in range(retry_count + 1):
            started = time.monotonic()
            try:
                with diagnostic_context(model=model, model_retry=retry_index, **service_audit), diagnostic_phase(
                    logger, "subject_review_model", timeout_seconds=timeout,
                ), vision_request_slot("generated-product-subject-review"):
                    response = http_json(
                        endpoint,
                        payload=_subject_review_payload(model, content, api_style),
                        api_key=api_key, timeout=timeout, retries=0,
                    )
                    audit = _normalize_product_review(_json_object(_response_text(response)), model, response, require_state_evidence=True)
                attempts.append({"model": model, "retry": retry_index, "ok": True,
                                 "duration_seconds": round(time.monotonic() - started, 3)})
                audit.update({
                    **service_audit,
                    "original_image": str(original_image.resolve()),
                    "generated_images": {slot: str(path.resolve()) for slot, path in generated_images.items()},
                    "feature_detail_image": str(feature_detail.resolve()),
                    "reference_images": [str(path.resolve()) for path in reference_images if path.is_file()],
                    "action_reference_images": [str(path.resolve()) for path in actions],
                    "attempts": attempts,
                })
                save_json(destination, audit)
                return audit
            except VisionRateLimited as error:
                attempts.append({
                    "model": model, "retry": retry_index, "ok": False,
                    "duration_seconds": round(time.monotonic() - started, 3),
                    "error": str(error)[:500], "error_type": type(error).__name__,
                })
                save_json(destination, {
                    **service_audit, "available": False, "reason": "主体复核并发限流", "attempts": attempts,
                })
                raise
            except Exception as error:
                if isinstance(error, HttpRequestError) and error.retry_after:
                    retry_after = max(retry_after, error.retry_after)
                attempts.append({"model": model, "retry": retry_index, "ok": False,
                                 "duration_seconds": round(time.monotonic() - started, 3),
                                 "error": str(error)[:500], "error_type": type(error).__name__,
                                 "status_code": getattr(error, "status_code", None),
                                 "upstream_error_code": getattr(error, "upstream_error_code", None),
                                 "timeout_seconds": timeout})
    save_json(destination, {
        **service_audit,
        "available": False,
        "reason": "商品级主体复核模型请求失败",
        "original_image": str(original_image.resolve()),
        "generated_images": {slot: str(path.resolve()) for slot, path in generated_images.items()},
        "reference_images": [str(path.resolve()) for path in reference_images if path.is_file()],
        "attempts": attempts,
    })
    raise VisionTransientFailure("商品级主体复核模型请求失败", retry_after=retry_after)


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
    try:
        endpoint, api_key, models, api_style = _subject_review_connection(config)
    except ValueError as error:
        audit = {
            "available": False, "passed": False, "confidence": 0.0,
            "reason": str(error), "generation_round": generation_round,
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
    for model in models:
        for retry_index in range(retry_count + 1):
            started = time.monotonic()
            try:
                with vision_request_slot("generated-feature-subject-review"):
                    response = http_json(
                        endpoint,
                        payload=_subject_review_payload(model, content, api_style),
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
