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


def adapt_listing_for_template(
    draft: ProductDraft,
    template_key: str,
    config: dict[str, str] | None = None,
    *,
    source_file: str = "publication_copy_adapter",
) -> tuple[ProductDraft, dict[str, Any]]:
    """按发布模板映射/翻译 Listing，并返回可审计结果。"""

    template = get_platform_template(template_key)
    audit: dict[str, Any] = {
        "template_key": template.key,
        "adapter": template.copy_adapter,
        "target_language": template.language,
        "mapped_source_fields": [],
    }
    if template.copy_adapter != "amazon-us":
        raise ValueError(f"UNSUPPORTED_COPY_ADAPTER: {template.copy_adapter}")

    audit["mapped_source_fields"] = _map_english_vision_sources(draft, source_file)
    draft, translation = translate_missing_listing_fields(
        draft, config, source_file=source_file,
    )
    audit["translation"] = translation
    audit["ok"] = bool(translation.get("ok")) or not translation.get("requested_fields")
    audit["remaining_fields"] = translation.get("remaining_fields", [])
    return draft, audit
