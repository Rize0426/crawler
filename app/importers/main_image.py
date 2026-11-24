"""Generate a missing import main image only from positively identified evidence."""

from __future__ import annotations

import hashlib
import json
import logging
from pathlib import Path
from typing import Any

from PIL import Image, ImageOps

from app.config import normalize_model_config
from app.diagnostics import diagnostic_context, diagnostic_event
from app.domain.contracts import AssetRole, ProductDraft
from app.generation.images import _white_background_check, generate_product_main_image
from app.generation.rate_limit import ImageGenerationCancelled, product_image_generation_lock
from app.io_utils import save_json

logger = logging.getLogger(__name__)
MAIN_VERSION = "import-white-main-v1"
MAIN_PROMPT = (
    "Edit this reference into a single complete product photograph on pure white (#FFFFFF). "
    "Preserve the exact product identity, complete shape, pose, proportions, component colors, "
    "attached parts, material and 3D-print texture. Remove only background, captions, arrows, "
    "dimensions and watermarks. Do not invent missing parts or change the product. "
    "Keep the entire product inside the frame with white margin. No text, collage or extra objects."
)


def ensure_import_main_image(
    draft: ProductDraft, analysis: dict[str, Any], config: dict[str, str], destination: Path,
    *, cancel_check=None, force: bool = False,
) -> dict[str, Any]:
    """Keep verified originals; cache generated results without discarding source fields."""

    def cancelled():
        if cancel_check and cancel_check():
            raise ImageGenerationCancelled("商品导入已取消")

    config = normalize_model_config(config)
    cancelled()
    # Keep results in asset order; the worker binds roles and SKU labels by index.
    results = {str(Path(item["file"]).resolve()): dict(item)
               for item in analysis.get("images", []) if isinstance(item, dict) and item.get("file")}
    images = [results.get(str(Path(asset.path).resolve()), {
        "file": str(Path(asset.path).resolve()), "role": "other", "confidence": 0,
    }) for asset in draft.assets]
    analysis = {**analysis, "images": images, "warnings": list(analysis.get("warnings") or [])}
    eligible = [(asset, item) for asset, item in zip(draft.assets, images)
                if asset.valid and Path(asset.path).is_file()
                and item.get("role") not in {"style_reference", "spec_1_image", "spec_2_image", "spec_3_image"}
                and item.get("is_style_reference") is not True]
    # An explicitly named main is an existing user-owned role, not new visual evidence.
    explicit = next(((asset, item) for asset, item in eligible if item.get("role") == "main"
                     and item.get("source") in {"filename_rules", "local_rules"}
                     and item.get("has_visible_text") is not True
                     and item.get("single_product_subject") is not False), None)
    if explicit:
        analysis["main_image"] = explicit[1]["file"]
        analysis["main_image_generation"] = {"status": "original_role_preserved", "attempts": 0}
        return analysis
    clean = next(((asset, item) for asset, item in eligible
                  if item.get("role") == "main" and item.get("white_background") is True
                  and item.get("has_visible_text") is False
                  and item.get("single_product_subject") is True
                  and float(item.get("confidence") or 0) >= .8), None)
    if clean:
        analysis["main_image"] = clean[1]["file"]
        analysis["main_image_generation"] = {"status": "original_reused", "attempts": 0}
        return analysis
    # A filename or a white border alone must never promote an information sheet.
    for asset, item in zip(draft.assets, images):
        if item.get("role") == "main" or asset.role == AssetRole.MAIN:
            item.update(role="detail", category="detail_images")
            asset.role = AssetRole.DETAIL
    analysis["main_image"] = None
    analysis["detail_images"] = [item["file"] for item in images if item.get("role") in {"detail", "other"}]
    reference = next(((asset, item) for asset, item in eligible
                      if analysis.get("same_subject") is True
                      and item.get("single_product_subject") is True
                      and (isinstance(item.get("has_visible_text"), bool)
                           or item.get("source") == "validated_subject_crop")
                      and float(item.get("confidence") or 0) >= .8), None)
    if reference is None:
        analysis["main_image_generation"] = {"status": "reference_review_required", "attempts": 0}
        if draft.assets:
            analysis["requires_review"] = True
            analysis["warnings"].append("缺少合格白底主图，且未确认可用的完整商品参考图，请人工确认后补图")
        return analysis
    source, _ = reference
    fingerprint = hashlib.sha256(json.dumps({
        "version": MAIN_VERSION, "source": hashlib.sha256(Path(source.path).read_bytes()).hexdigest(),
        "endpoint": config.get("AIHUB_IMAGE_BASE_URL", config.get("AIHUB_BASE_URL", "")),
        "model": config.get("AIHUB_IMAGE_MODEL", ""), "prompt": MAIN_PROMPT,
    }, sort_keys=True).encode()).hexdigest()
    output = destination / "import-white-main.jpg"
    result_path = destination / "import-main-result.json"
    with diagnostic_context(trace_path=destination / "processing-diagnostics.jsonl"), product_image_generation_lock(
        f"import-main:{destination.resolve()}", timeout=360, cancel_check=cancel_check,
    ):
        cancelled()
        cached = {}
        try:
            cached = json.loads(result_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            pass
        reused = not force and isinstance(cached, dict) and cached.get("fingerprint") == fingerprint
        result = cached.get("result", {}) if reused else {}
        if reused and result.get("ok"):
            try:
                reused = cached.get("sha256") == hashlib.sha256(output.read_bytes()).hexdigest()
                with Image.open(output) as image:
                    reused = reused and _white_background_check(ImageOps.exif_transpose(image).convert("RGB"))["passed"]
            except (OSError, ValueError):
                reused = False
        if not reused:
            result = generate_product_main_image(
                config, MAIN_PROMPT, output, Path(source.path),
                request_idempotency_key=hashlib.sha256(
                    f"{MAIN_VERSION}:{destination.resolve()}:{fingerprint}".encode()
                ).hexdigest(), cancel_check=cancel_check,
            )
            cancelled()
            if result.get("ok"):
                try:
                    with Image.open(output) as image:
                        valid = _white_background_check(ImageOps.exif_transpose(image).convert("RGB"))["passed"]
                    if not valid:
                        result = {**result, "ok": False, "error_code": "IMAGE_BACKGROUND_NOT_WHITE"}
                except (OSError, ValueError):
                    result = {**result, "ok": False, "error_code": "IMAGE_OUTPUT_INVALID"}
            save_json(result_path, {
                "fingerprint": fingerprint, "result": result,
                "sha256": hashlib.sha256(output.read_bytes()).hexdigest() if result.get("ok") else None,
            })
        audit = {**result, "reused": reused, "reference": source.path,
                 "status": "generated" if result.get("ok") else "failed"}
        analysis["main_image_generation"] = audit
        draft.form_data["_import_main_generation"] = audit
        diagnostic_event(logger, "import_main_finished", ok=result.get("ok"), reused=reused,
                         error_code=result.get("error_code"), attempts=result.get("attempts", 0))
    # Generation is not a semantic inspection of the output. Keep review visible.
    analysis["requires_review"] = True
    if not result.get("ok"):
        analysis["warnings"].append(
            "白底主图生成失败，已保留原始图片和商品字段；请检查图片服务或补传主图"
        )
        return analysis
    from app.product_processing import image_asset

    main = image_asset(output, AssetRole.MAIN, max((asset.position for asset in draft.assets), default=-1) + 1)
    draft.assets.append(main)
    analysis["images"].append({
        "file": main.path, "role": "main", "category": "main_image", "white_background": True,
        "has_visible_text": None, "single_product_subject": None, "confidence": 0,
        "source": "image_generation", "sku_labels": [],
    })
    analysis["main_image"] = main.path
    analysis["warnings"].append("已生成白底主图，请核对主体完整性、配色和文字移除结果后保存")
    return analysis
