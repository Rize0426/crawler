"""Amazon 美国站发布文案转换器。

视觉与导入层保留原文；本模块由发布模板适配器调用。没有服务配置或服务返回
不可用内容时，保留中文审计字段，不把未经转换的中文写入英文栏位。
"""

from __future__ import annotations

import json
import re
from typing import Any
from urllib.parse import urlsplit

from app.config import text_api_endpoint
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


def _pending_translation(draft: ProductDraft, sources: dict[str, Any]) -> dict[str, Any]:
    existing_bullets = [item.value for item in draft.listing.bullet_points]
    pending_bullets = [
        sources["bullet_points"][index] if index < len(sources["bullet_points"]) and _needs_translation(existing_bullets[index]) else ""
        for index in range(5)
    ]
    pending: dict[str, Any] = {}
    if sources["title"] and _needs_translation(draft.listing.english_title.value):
        pending["title"] = sources["title"]
    if any(pending_bullets):
        pending["bullet_points"] = pending_bullets
    if sources["description"] and _needs_translation(draft.listing.description.value):
        pending["description"] = sources["description"]
    if sources["search_terms"] and _needs_translation(draft.listing.search_terms.value):
        pending["search_terms"] = sources["search_terms"]
    return pending


def _translation_routes(settings: dict[str, str]) -> list[dict[str, str]]:
    from app.config import normalize_model_config, text_api_style

    settings = normalize_model_config(settings)
    base_url = (settings.get("AIHUB_BASE_URL") or settings.get("AIHUB_IMAGE_BASE_URL") or "").rstrip("/")
    api_key = settings.get("AIHUB_API_KEY") or settings.get("AIHUB_IMAGE_API_KEY") or ""
    model = (settings.get("AIHUB_TEXT_MODEL") or settings.get("AIHUB_LIGHT_TEXT_MODEL") or "").strip()
    routes: list[dict[str, str]] = []
    if base_url and api_key and model:
        routes.append({
            "channel": "primary", "base_url": base_url, "api_key": api_key, "model": model,
            "api_style": text_api_style(settings),
        })
        routes.extend({
            "channel": "same_channel_fallback", "base_url": base_url,
            "api_key": api_key, "model": fallback_model,
            "api_style": text_api_style(settings),
        } for fallback_model in dict.fromkeys(
            value.strip() for value in settings.get("AIHUB_TEXT_FALLBACK_MODELS", "").split(",")
            if value.strip() and value.strip() != model
        ))
    alternate_model = settings.get("AIHUB_TEXT_FALLBACK_MODEL", "").strip()
    explicit_base = settings.get("AIHUB_TEXT_FALLBACK_BASE_URL", "").rstrip("/")
    alternate_base = explicit_base or settings.get("AIHUB_IMAGE_BASE_URL", "").rstrip("/")
    alternate_key = settings.get("AIHUB_TEXT_FALLBACK_API_KEY") or settings.get("AIHUB_IMAGE_API_KEY") or ""
    if alternate_model and alternate_base and alternate_key:
        routes.append({
            "channel": "alternate_fallback", "base_url": alternate_base, "api_key": alternate_key,
            "model": alternate_model,
            "api_style": settings.get("AIHUB_TEXT_FALLBACK_API_STYLE", "").strip().lower() or (
                "chat_completions" if explicit_base else "responses"
            ),
        })
    return routes


def _translation_response(response: dict[str, Any]) -> dict[str, Any]:
    content = response.get("output_text")
    if not content:
        choices = response.get("choices") or []
        if choices and isinstance(choices[0], dict):
            content = (choices[0].get("message") or {}).get("content")
    if not content:
        content = "".join(
            str(part.get("text") or "")
            for item in response.get("output") or []
            if isinstance(item, dict)
            for part in item.get("content") or []
            if isinstance(part, dict) and part.get("type") == "output_text"
        )
    return _json_object(content)


def translate_missing_listing_fields(
    draft: ProductDraft,
    config: dict[str, str] | None = None,
    *,
    source_file: str = "listing_translation",
) -> tuple[ProductDraft, dict[str, Any]]:
    """按主备通道补齐英文 Listing，保留已成功的字段和逐次调用审计。"""

    sources = _translation_sources(draft)
    pending = _pending_translation(draft, sources)
    requested = list(pending)
    audit: dict[str, Any] = {
        "called": False, "ok": not requested, "model": None,
        "requested_fields": requested, "translated_fields": [],
        "remaining_fields": requested, "attempts": [],
    }
    if not requested:
        return draft, audit
    routes = _translation_routes(config or {})
    if not routes:
        audit["reason"] = "text_translation_not_configured"
        return draft, audit

    instruction = (
        "将以下中文商品原文转换为自然、简洁、符合 Amazon 美国站表单的英语 Listing。"
        "不得新增事实、品牌、功能、尺寸或合规承诺；title 使用英文可打印字符并控制在 30-150 字符，"
        "bullet_points 每条保持简洁清晰。只返回 JSON 对象，"
        "键名必须与输入一致。bullet_points 必须保持 5 个位置，空字符串位置保持空。\n"
    )
    audit["called"] = True
    for route in routes:
        style = route.get("api_style", "chat_completions")
        attempt: dict[str, Any] = {
            "channel": route["channel"], "model": route["model"],
            "api_host": urlsplit(route["base_url"]).hostname,
        }
        audit.update(attempt)
        try:
            endpoint = text_api_endpoint(route["base_url"], style)
            attempt["endpoint"] = urlsplit(endpoint).path
            audit.update(attempt)
            prompt = instruction + f"输入：{json.dumps(pending, ensure_ascii=False)}"
            messages = [
                {"role": "system", "content": "Return one valid JSON object only."},
                {"role": "user", "content": prompt},
            ]
            payload: dict[str, Any] = {"model": route["model"]}
            if style == "responses":
                payload["input"] = messages
            else:
                payload.update({"messages": messages, "temperature": 0, "max_tokens": 2400})
            response = http_json(
                endpoint, payload=payload, api_key=route["api_key"], timeout=60, retries=0,
            )
            parsed = _translation_response(response)
            attempt["response_id"] = response.get("id")
            for field_name in ("title", "bullet_points", "description", "search_terms"):
                if field_name == "bullet_points":
                    if field_name not in pending:
                        continue
                    bullets = parsed.get(field_name)
                    if isinstance(bullets, str):
                        bullets = _source_list(bullets)
                    if not isinstance(bullets, list):
                        continue
                    for index, raw_value in enumerate(bullets[:5]):
                        value = _english_value(raw_value)
                        if value and pending["bullet_points"][index]:
                            draft.listing.bullet_points[index] = SourceField(
                                value=value, source=FieldSource.LLM,
                                source_file=source_file, confidence=1.0, confirmed=True,
                            )
                            if field_name not in audit["translated_fields"]:
                                audit["translated_fields"].append(field_name)
                    continue
                target = getattr(draft.listing, "english_title" if field_name == "title" else field_name)
                if not _needs_translation(target.value):
                    continue
                value = _english_value(parsed.get(field_name))
                if not value:
                    continue
                incoming = SourceField(
                    value=value, source=FieldSource.LLM,
                    source_file=source_file, confidence=1.0, confirmed=True,
                )
                setattr(draft.listing, "english_title" if field_name == "title" else field_name, incoming)
                if field_name == "title" and (draft.title.value in (None, "") or _contains_cjk(draft.title.value)):
                    draft.title = incoming.model_copy(deep=True)
                if field_name not in audit["translated_fields"]:
                    audit["translated_fields"].append(field_name)
            pending = _pending_translation(draft, sources)
            audit["remaining_fields"] = list(pending)
            attempt.update({"ok": not pending, "remaining_fields": list(pending)})
            if pending:
                attempt["error"] = "Translation response did not fill all requested English fields"
            audit["attempts"].append(attempt)
            if not pending:
                audit.update({"ok": True, "response_id": response.get("id")})
                return draft, audit
        except Exception as error:
            attempt.update({"ok": False, "error": str(error)[:300]})
            audit["attempts"].append(attempt)
    audit["error"] = audit["attempts"][-1]["error"]
    return draft, audit
