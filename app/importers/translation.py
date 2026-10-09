"""Amazon 美国站发布文案转换器。

视觉与导入层保留原文；本模块由发布模板适配器调用。没有服务配置或服务返回
不可用内容时，保留中文审计字段，不把未经转换的中文写入英文栏位。
"""

from __future__ import annotations

import json
import re
from typing import Any

from app.domain.contracts import FieldSource, ProductDraft, SourceField
from app.http_client import http_json


def _contains_cjk(value: Any) -> bool:
    return bool(re.search(r"[\u3400-\u9fff]", str(value or "")))


def _english_value(value: Any) -> str:
    """只接受不含中文字符的翻译结果，避免错误响应污染英文 Listing。"""

    text = str(value or "").strip()
    return text if text and not _contains_cjk(text) else ""


def _source_list(value: Any) -> list[str]:
    """把审计字段中的字符串或列表统一成逐条中文源文本。"""

    if isinstance(value, list):
        return [str(item).strip() for item in value if str(item).strip()]
    text = str(value or "").strip()
    if not text:
        return []
    values: list[str] = []
    for line in text.splitlines():
        line = re.sub(r"^\s*(?:bullet\s*)?[1-5]\s*[.、:：)]\s*", "", line, flags=re.I).strip()
        if line:
            values.append(line)
    return values or [text]


def _json_object(content: Any) -> dict[str, Any]:
    """兼容纯 JSON、Markdown 代码块和网关包裹的文本响应。"""

    text = str(content or "").strip()
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.I | re.S)
    try:
        value = json.loads(text)
        return value if isinstance(value, dict) else {}
    except json.JSONDecodeError:
        match = re.search(r"\{.*\}", text, re.S)
        if not match:
            return {}
        try:
            value = json.loads(match.group(0))
            return value if isinstance(value, dict) else {}
        except json.JSONDecodeError:
            return {}


def _translation_sources(draft: ProductDraft) -> dict[str, Any]:
    """从导入审计字段和视觉原文中收集中文源文本。"""

    form_data = draft.form_data if isinstance(draft.form_data, dict) else {}
    title = (
        form_data.get("title_zh") or form_data.get("listing_title_zh")
        or form_data.get("vision_source_title")
    )
    if not title and _contains_cjk(draft.title.value):
        title = draft.title.value

    bullets = _source_list(
        form_data.get("bullets_zh") or form_data.get("listing_bullets_zh")
        or form_data.get("vision_source_bullets")
    )
    if not bullets:
        bullets = [str(item.value).strip() for item in draft.listing.bullet_points if _contains_cjk(item.value)]

    description = (
        form_data.get("description_zh") or form_data.get("listing_description_zh")
        or form_data.get("vision_source_description")
    )
    if not description and _contains_cjk(draft.listing.description.value):
        description = draft.listing.description.value
    search_terms = (
        form_data.get("search_terms_zh") or form_data.get("listing_search_terms_zh")
        or form_data.get("vision_source_search_terms")
    )
    if not search_terms and _contains_cjk(draft.listing.search_terms.value):
        search_terms = draft.listing.search_terms.value
    return {
        "title": str(title or "").strip(),
        "bullet_points": bullets,
        "description": str(description or "").strip(),
        "search_terms": str(search_terms or "").strip(),
    }


def _needs_translation(value: Any) -> bool:
    """判断目标栏位为空或仍为中文。已有英文人工值不得被翻译覆盖。"""

    return value in (None, "") or _contains_cjk(value)


def translate_missing_listing_fields(
    draft: ProductDraft,
    config: dict[str, str] | None = None,
    *,
    source_file: str = "listing_translation",
) -> tuple[ProductDraft, dict[str, Any]]:
    """把中文原文转换为缺失的 Amazon US Listing 字段。"""

    sources = _translation_sources(draft)
    existing_bullets = [item.value for item in draft.listing.bullet_points]
    pending_bullets = [
        sources["bullet_points"][index] if index < len(sources["bullet_points"]) and _needs_translation(existing_bullets[index]) else ""
        for index in range(5)
    ]
    pending_bullet_indexes = [index for index, value in enumerate(pending_bullets) if value]
    pending: dict[str, Any] = {}
    if sources["title"] and _needs_translation(draft.listing.english_title.value):
        pending["title"] = sources["title"]
    if any(pending_bullets):
        pending["bullet_points"] = pending_bullets
    if sources["description"] and _needs_translation(draft.listing.description.value):
        pending["description"] = sources["description"]
    if sources["search_terms"] and _needs_translation(draft.listing.search_terms.value):
        pending["search_terms"] = sources["search_terms"]

    requested = list(pending)
    audit: dict[str, Any] = {
        "called": False, "ok": not requested, "model": None,
        "requested_fields": requested, "translated_fields": [],
    }
    if not requested:
        return draft, audit

    settings = config or {}
    base_url = (settings.get("AIHUB_BASE_URL") or settings.get("AIHUB_IMAGE_BASE_URL") or "").rstrip("/")
    api_key = settings.get("AIHUB_API_KEY") or settings.get("AIHUB_IMAGE_API_KEY") or ""
    model = (settings.get("AIHUB_TEXT_MODEL") or settings.get("AIHUB_LIGHT_TEXT_MODEL") or "").strip()
    if not base_url or not api_key or not model:
        audit["reason"] = "text_translation_not_configured"
        audit["remaining_fields"] = requested
        return draft, audit

    prompt = (
        "将以下中文商品原文转换为自然、简洁、符合 Amazon 美国站表单的英语 Listing。"
        "不得新增事实、品牌、功能、尺寸或合规承诺；title 使用英文可打印字符并控制在 30-150 字符，"
        "bullet_points 每条保持简洁清晰。只返回 JSON 对象，"
        "键名必须与输入一致。bullet_points 必须保持 5 个位置，空字符串位置保持空。\n"
        f"输入：{json.dumps(pending, ensure_ascii=False)}"
    )
    audit.update({"called": True, "model": model})
    try:
        response = http_json(
            f"{base_url}/chat/completions",
            payload={
                "model": model,
                "messages": [
                    {"role": "system", "content": "Return one valid JSON object only."},
                    {"role": "user", "content": prompt},
                ],
                "temperature": 0,
                "max_tokens": 2400,
            },
            api_key=api_key,
            timeout=60,
            retries=0,
        )
        choice = (response.get("choices") or [{}])[0]
        message = choice.get("message") if isinstance(choice, dict) else {}
        parsed = _json_object((message or {}).get("content") if isinstance(message, dict) else "")
        translated_fields: list[str] = []

        translated_title = _english_value(parsed.get("title"))
        if translated_title and _needs_translation(draft.listing.english_title.value):
            incoming = SourceField(
                value=translated_title, source=FieldSource.LLM,
                source_file=source_file, confidence=1.0, confirmed=True,
            )
            draft.listing.english_title = incoming
            if draft.title.value in (None, "") or _contains_cjk(draft.title.value):
                draft.title = incoming.model_copy(deep=True)
            translated_fields.append("title")

        translated_bullets = parsed.get("bullet_points")
        if isinstance(translated_bullets, str):
            translated_bullets = _source_list(translated_bullets)
        if isinstance(translated_bullets, list):
            for index, raw_value in enumerate(translated_bullets[:5]):
                translated = _english_value(raw_value)
                if translated and _needs_translation(draft.listing.bullet_points[index].value):
                    draft.listing.bullet_points[index] = SourceField(
                        value=translated, source=FieldSource.LLM,
                        source_file=source_file, confidence=1.0, confirmed=True,
                    )
                    if "bullet_points" not in translated_fields:
                        translated_fields.append("bullet_points")

        for field_name in ("description", "search_terms"):
            translated = _english_value(parsed.get(field_name))
            target = getattr(draft.listing, field_name)
            if translated and _needs_translation(target.value):
                setattr(target, "value", translated)
                target.source = FieldSource.LLM
                target.source_file = source_file
                target.confidence = 1.0
                target.confirmed = True
                translated_fields.append(field_name)

        remaining_fields: list[str] = []
        if "title" in requested and _needs_translation(draft.listing.english_title.value):
            remaining_fields.append("title")
        if "bullet_points" in requested and any(
            _needs_translation(draft.listing.bullet_points[index].value)
            for index in pending_bullet_indexes
        ):
            remaining_fields.append("bullet_points")
        if "description" in requested and _needs_translation(draft.listing.description.value):
            remaining_fields.append("description")
        if "search_terms" in requested and _needs_translation(draft.listing.search_terms.value):
            remaining_fields.append("search_terms")
        audit["translated_fields"] = translated_fields
        audit["remaining_fields"] = remaining_fields
        audit["ok"] = not remaining_fields
        audit["response_id"] = response.get("id")
    except Exception as error:
        audit.update({"ok": False, "error": str(error)[:300], "remaining_fields": requested})
    return draft, audit
