"""发布模板文案适配器。

视觉服务只负责保留原文和可见事实；发布模板负责把原文转换为目标平台字段。
"""

from __future__ import annotations

import re
from typing import Any

from app.domain.contracts import FieldSource, ProductDraft, SourceField
from app.export.templates import get_platform_template
from app.importers.translation import translate_missing_listing_fields


def _contains_cjk(value: Any) -> bool:
    return bool(re.search(r"[\u3400-\u9fff]", str(value or "")))


def _source_list(value: Any) -> list[str]:
    if isinstance(value, list):
        return [str(item).strip() for item in value if str(item).strip()]
    text = str(value or "").strip()
    return [line.strip() for line in text.splitlines() if line.strip()] if text else []


def _vision_field(value: str, source_file: str) -> SourceField[str]:
    return SourceField(
        value=value, source=FieldSource.VISION, source_file=source_file,
        confidence=0.8, confirmed=False,
    )


def _map_english_vision_sources(draft: ProductDraft, source_file: str) -> list[str]:
    """把视觉逐字提取的英文原文映射到 Amazon 字段，不做翻译或改写。"""

    form_data = draft.form_data if isinstance(draft.form_data, dict) else {}
    mapped: list[str] = []
    title = str(form_data.get("vision_source_title") or "").strip()
    if title and not _contains_cjk(title) and draft.listing.english_title.value in (None, ""):
        incoming = _vision_field(title, source_file)
        draft.listing.english_title = incoming
        if draft.title.value in (None, ""):
            draft.title = incoming.model_copy(deep=True)
        mapped.append("title")

    bullets = _source_list(form_data.get("vision_source_bullets"))
    for index, value in enumerate(bullets[:5]):
        if _contains_cjk(value) or draft.listing.bullet_points[index].value not in (None, ""):
            continue
        draft.listing.bullet_points[index] = _vision_field(value, source_file)
        if "bullet_points" not in mapped:
            mapped.append("bullet_points")

    for source_key, field_name in (
        ("vision_source_description", "description"),
        ("vision_source_search_terms", "search_terms"),
    ):
        value = str(form_data.get(source_key) or "").strip()
        target = getattr(draft.listing, field_name)
        if value and not _contains_cjk(value) and target.value in (None, ""):
            setattr(draft.listing, field_name, _vision_field(value, source_file))
            mapped.append(field_name)
    return mapped


def _map_chinese_sources(draft: ProductDraft, source_file: str) -> list[str]:
    """把确认表单中的中文原文映射到妙手字段，不覆盖人工值。"""

    form_data = draft.form_data if isinstance(draft.form_data, dict) else {}
    mapped: list[str] = []

    title_candidates = (
        form_data.get("title_zh"), form_data.get("listing_title_zh"),
        form_data.get("vision_source_title"), draft.title.value,
        draft.listing.english_title.value,
    )
    title = next((str(value).strip() for value in title_candidates if str(value or "").strip()), "")
    if title and (draft.title.value in (None, "") or not draft.title.confirmed):
        draft.title = _vision_field(title, source_file) if form_data.get("vision_source_title") else SourceField(
            value=title, source=FieldSource.STRUCTURED_FILE, source_file=source_file,
            confidence=1.0, confirmed=False,
        )
        mapped.append("title")
    # 旧 Listing 字段名称为 english_title；在领域模型迁移前将其作为通用标题镜像。
    if draft.listing.english_title.value in (None, "") and title:
        draft.listing.english_title = draft.title.model_copy(deep=True)
        if "listing.english_title" not in mapped:
            mapped.append("listing.english_title")

    bullets = _source_list(form_data.get("bullets_zh") or form_data.get("selling_points"))
    for index, value in enumerate(bullets[:5]):
        if draft.listing.bullet_points[index].value in (None, ""):
            draft.listing.bullet_points[index] = SourceField(
                value=value, source=FieldSource.STRUCTURED_FILE, source_file=source_file,
                confidence=1.0, confirmed=False,
            )
            if "bullet_points" not in mapped:
                mapped.append("bullet_points")
    for source_key, field_name in (
        ("description_zh", "description"), ("listing_description_zh", "description"),
        ("search_terms_zh", "search_terms"),
    ):
        value = str(form_data.get(source_key) or "").strip()
        target = getattr(draft.listing, field_name)
        if value and target.value in (None, ""):
            setattr(draft.listing, field_name, SourceField(
                value=value, source=FieldSource.STRUCTURED_FILE, source_file=source_file,
                confidence=1.0, confirmed=False,
            ))
            mapped.append(field_name)
    return mapped


def adapt_listing_for_template(
    draft: ProductDraft,
    template_key: str,
    config: dict[str, str] | None = None,
    *,
    source_file: str = "publication_copy_adapter",
) -> tuple[ProductDraft, dict[str, Any]]:
    """按发布模板映射/翻译 Listing，并返回可审计结果。"""

    template = get_platform_template(template_key)
    from app.product_preparation import preparation_current

    if "_preparation" in draft.form_data:
        current = preparation_current(draft, template_key)
        previous = draft.form_data.get("_publication_copy_audit") or {}
        return draft, {**previous, "called": False, "reused": current,
                       "ok": current and bool(previous.get("ok")),
                       "reason": "ingestion_preparation" if current else "preparation_requires_refresh"}
    if template_key == "miaoshou-crossborder-v1":
        from app.export.crossborder import adapt_crossborder_copy

        return adapt_crossborder_copy(draft, config)
    audit: dict[str, Any] = {
        "template_key": template.key,
        "adapter": template.copy_adapter,
        "target_language": template.language,
        "mapped_source_fields": [],
    }
    if template.copy_adapter == "douyin-miaoshou-v1":
        audit["mapped_source_fields"] = _map_chinese_sources(draft, source_file)
        audit["translation"] = {"ok": True, "requested_fields": [], "remaining_fields": []}
        audit["ok"] = True
        audit["remaining_fields"] = []
        return draft, audit
    if template.copy_adapter != "amazon-us":
        raise ValueError(f"UNSUPPORTED_COPY_ADAPTER: {template.copy_adapter}")

    audit["mapped_source_fields"] = _map_english_vision_sources(draft, source_file)
    draft, translation = translate_missing_listing_fields(
        draft, config, source_file=source_file,
    )
    audit["translation"] = translation
    audit["ok"] = bool(translation.get("ok")) or not translation.get("requested_fields")
    audit["remaining_fields"] = translation.get("remaining_fields", [])
    if draft.form_data.get("product_processing_profile") == "amazon-us-v1":
        from app.api.validation import validate_product

        copy_issues = [issue for issue in validate_product(draft, template_key)
                       if issue.field and issue.field.startswith("listing.")]
        audit["validation_issues"] = [issue.model_dump(mode="json") for issue in copy_issues]
        audit["ok"] = audit["ok"] and not copy_issues
        if audit["ok"]:
            draft.form_data.pop("_amazon_copy_error", None)
        else:
            draft.form_data["_amazon_copy_error"] = "Amazon 英文文案待核对：" + (
                "；".join(issue.message for issue in copy_issues)
                or "部分原文未成功转换为英文，请检查服务配置后重试或手工补充"
            )
    return draft, audit
