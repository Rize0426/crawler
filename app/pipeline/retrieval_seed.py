"""Resolve source-language retrieval text independently from publication copy."""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from app.config import text_api_endpoint
from app.domain.contracts import ImageTextLanguage, ProductDraft
from app.http_client import http_json
from app.io_utils import save_json
from app.pipeline.context import PipelineContext
from app.pipeline.search import extract_core_phrase
from app.product_sources.routing import ProductSourceRoute


class RetrievalSeedError(RuntimeError):
    """The selected source cannot be queried from the available product facts."""


RETRIEVAL_SEED_VERSION = "category-queries-v5"


def _contains_cjk(value: object) -> bool:
    return bool(re.search(r"[\u3400-\u9fff]", str(value or "")))


def _usable(value: object, language: ImageTextLanguage) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    if language == ImageTextLanguage.EN:
        return text if not _contains_cjk(text) and re.search(r"[A-Za-z]", text) else ""
    return text


def _values(value: object) -> list[str]:
    if isinstance(value, list):
        return [str(item).strip() for item in value if str(item).strip()]
    text = str(value or "").strip()
    return [text] if text else []


def _first_usable(values: list[object], language: ImageTextLanguage) -> str:
    return next((text for value in values if (text := _usable(value, language))), "")


def _response_object(response: dict[str, Any]) -> dict[str, Any]:
    content: object = response.get("output_text")
    if not content:
        choices = response.get("choices")
        if isinstance(choices, list) and choices and isinstance(choices[0], dict):
            message = choices[0].get("message")
            if isinstance(message, dict):
                content = message.get("content")
    if not content:
        output = response.get("output")
        if isinstance(output, list):
            texts = []
            for item in output:
                if not isinstance(item, dict) or not isinstance(item.get("content"), list):
                    continue
                texts.extend(
                    str(part.get("text") or "")
                    for part in item["content"]
                    if isinstance(part, dict) and part.get("type") == "output_text"
                )
            content = "".join(texts)
    text = str(content or "").strip()
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.I | re.S)
    try:
        value = json.loads(text)
    except json.JSONDecodeError:
        match = re.search(r"\{.*\}", text, re.S)
        if not match:
            return {}
        try:
            value = json.loads(match.group(0))
        except json.JSONDecodeError:
            return {}
    return value if isinstance(value, dict) else {}


def _validated_english_retrieval(parsed: dict[str, Any]) -> dict[str, Any]:
    resolved: dict[str, Any] = {}
    limits = {"title": 200, "core_phrase": 100, "search_terms": 250}
    for key, limit in limits.items():
        raw = parsed.get(key)
        if not isinstance(raw, str):
            raise ValueError(f"转换结果 {key} 必须是英文字符串")
        value = " ".join(raw.split())
        if (
            not value or len(value) > limit
            or not re.fullmatch(r"[\x20-\x7e]+", value)
            or not re.search(r"[A-Za-z]", value)
        ):
            raise ValueError(f"转换结果 {key} 不是有效的 ASCII 英文文本")
        resolved[key] = value
    category_tokens = re.findall(r"[A-Za-z0-9]+(?:[-'][A-Za-z0-9]+)?", resolved["core_phrase"])
    if not 1 <= len(category_tokens) <= 8:
        raise ValueError("转换结果 core_phrase 必须是 1-8 个英文单词的具体商品品类")
    if resolved["core_phrase"].lower() in {"product", "item", "object", "goods"}:
        raise ValueError("转换结果 core_phrase 过于泛化")
    alternatives = parsed.get("alternate_queries", [])
    if not isinstance(alternatives, list) or len(alternatives) > 3:
        raise ValueError("alternate_queries 必须是至多 3 个英文检索词")
    resolved["alternate_queries"] = []
    for query in alternatives:
        if (
            not isinstance(query, str) or not re.fullmatch(r"[\x20-\x7e]+", query)
            or not re.search(r"[A-Za-z]", query) or not 2 <= len(query.split()) <= 6
        ):
            raise ValueError("备选检索词必须是 2-6 个英文单词")
        normalized = " ".join(query.split())
        if normalized.casefold() not in {
            resolved["core_phrase"].casefold(),
            *(value.casefold() for value in resolved["alternate_queries"]),
        }:
            resolved["alternate_queries"].append(normalized)
    # An optional subtitle must never invalidate an otherwise usable main query.
    subtitle = parsed.get("subtitle_query")
    if isinstance(subtitle, str):
        subtitle = " ".join(subtitle.split())
        if (0 < len(subtitle) <= 250 and re.fullmatch(r"[\x20-\x7e]+", subtitle)
                and re.search(r"[A-Za-z]", subtitle) and len(subtitle.split()) <= 6):
            resolved["subtitle_query"] = subtitle
    return resolved


def _fingerprint(context: PipelineContext, route: ProductSourceRoute) -> str:
    digest = hashlib.sha256()
    digest.update(RETRIEVAL_SEED_VERSION.encode("utf-8"))
    digest.update(route.source.value.encode("utf-8"))
    digest.update(route.language.value.encode("utf-8"))
    if context.seed_listing_path.is_file():
        digest.update(context.seed_listing_path.read_bytes())
    draft = _load_draft(getattr(context, "product_draft_path", None))
    if draft is not None:
        # Runtime status, timestamps and generated assets change between stages.
        # Only fields consumed by this resolver determine the retrieval identity.
        form_keys = {
            route.search_keyword_field, route.exact_queries_field, route.title_field,
            "main_image_subtitle",
            "title_en", "title_zh", "attributes", "description_zh", "vision_source_description",
        }
        evidence = {
            "title": draft.title.value,
            "subtitle": draft.main_image_subtitle.value,
            "core_keyword": draft.core_keyword.value,
            "english_title": draft.listing.english_title.value,
            "search_terms": draft.listing.search_terms.value,
            "form_data": {key: draft.form_data.get(key) for key in sorted(form_keys)},
        }
        digest.update(json.dumps(evidence, ensure_ascii=False, sort_keys=True).encode("utf-8"))
    return digest.hexdigest()


def _load_draft(path: Path | None) -> ProductDraft | None:
    if path is None or not path.is_file():
        return None
    return ProductDraft.model_validate_json(path.read_text(encoding="utf-8"))


def _translate_english_retrieval(
    facts: dict[str, Any], config: dict[str, str],
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Create a narrow Amazon retrieval phrase without rewriting publication copy."""
    from app.config import normalize_model_config, text_api_style

    config = normalize_model_config(config)

    base_url = (config.get("AIHUB_BASE_URL") or config.get("AIHUB_IMAGE_BASE_URL") or "").rstrip("/")
    api_key = config.get("AIHUB_API_KEY") or config.get("AIHUB_IMAGE_API_KEY") or ""
    model = (config.get("AIHUB_LIGHT_TEXT_MODEL") or config.get("AIHUB_TEXT_MODEL") or "").strip()
    routes: list[dict[str, str]] = []
    if base_url and api_key and model:
        routes.append({
            "channel": "primary", "base_url": base_url, "api_key": api_key, "model": model,
            "api_style": text_api_style(config),
        })
        routes.extend({
            "channel": "same_channel_fallback", "base_url": base_url,
            "api_key": api_key, "model": fallback_model,
            "api_style": text_api_style(config),
        } for fallback_model in dict.fromkeys(
            value.strip() for value in config.get("AIHUB_TEXT_FALLBACK_MODELS", "").split(",")
            if value.strip() and value.strip() != model
        ))
    explicit_alternate_base = config.get("AIHUB_TEXT_FALLBACK_BASE_URL", "").rstrip("/")
    alternate_base = (explicit_alternate_base or config.get("AIHUB_IMAGE_BASE_URL") or "").rstrip("/")
    alternate_key = config.get("AIHUB_TEXT_FALLBACK_API_KEY") or config.get("AIHUB_IMAGE_API_KEY") or ""
    alternate_style = config.get("AIHUB_TEXT_FALLBACK_API_STYLE", "").strip().lower() or (
        "chat_completions" if explicit_alternate_base else "responses"
    )
    alternate_models = [
        config.get("AIHUB_TEXT_FALLBACK_MODEL", "").strip(),
        config.get("AIHUB_VISION_PRIMARY_MODEL", "").strip(),
        config.get("AIHUB_VISION_FALLBACK_MODEL", "").strip(),
    ]
    for alternate_model in dict.fromkeys(model for model in alternate_models if model):
        if alternate_base and alternate_key and not any(
            (route["base_url"], route["api_key"], route["model"])
            == (alternate_base, alternate_key, alternate_model)
            for route in routes
        ):
            routes.append({
                "channel": "alternate_fallback", "base_url": alternate_base,
                "api_key": alternate_key, "model": alternate_model,
                "api_style": alternate_style,
            })
    audit: dict[str, Any] = {
        "called": False, "ok": False, "model": model or None, "attempts": [],
    }
    if not routes:
        audit["error"] = "英文检索词转换服务未配置"
        return {}, audit

    prompt = (
        "Convert the following Chinese ecommerce facts into literal English retrieval text for Amazon product "
        "search. Do not invent a brand, material, dimensions, functions, or bundle contents. Return one JSON "
        "object with title, core_phrase, search_terms (strings), and alternate_queries (an array of 1-3 strings). "
        "title is a natural literal product title. core_phrase is a commercially searched 2-5 word noun phrase "
        "combining the distinguishing SUBJECT and the whole-product CATEGORY, not an accessory or component. "
        "Do not translate a playful product name or story literally into a search query. Omit 'concept', "
        "'design', slogans, manufacturing process, and long action sequences from queries. "
        "search_terms is a concise query, at most 6 words. alternate_queries use common marketplace synonyms "
        "for the SAME subject and whole-product category, each 2-6 words. Retain the distinguishing subject; "
        "do not broaden to unrelated generic toys, decor, or accessories. The queries are recall aids, "
        "not claims of finding an identical product. When facts include subtitle, also return subtitle_query: "
        "a literal English query of at most 6 words for that subtitle, or an empty string if unsupported. "
        "Use only ASCII English text.\nFacts: "
        + json.dumps(facts, ensure_ascii=False)
    )
    audit["called"] = True
    for route in routes:
        api_style = route.get("api_style", "chat_completions")
        route_audit = {
            "channel": route["channel"], "model": route["model"],
            "api_host": urlsplit(route["base_url"]).hostname,
        }
        try:
            endpoint = text_api_endpoint(route["base_url"], api_style)
            route_audit["endpoint"] = urlsplit(endpoint).path
            if api_style == "responses":
                payload = {
                    "model": route["model"],
                    "input": [
                        {"role": "system", "content": [
                            {"type": "input_text", "text": "Return one valid JSON object only."},
                        ]},
                        {"role": "user", "content": [
                            {"type": "input_text", "text": prompt},
                        ]},
                    ],
                }
            else:
                payload = {
                    "model": route["model"],
                    "messages": [
                        {"role": "system", "content": "Return one valid JSON object only."},
                        {"role": "user", "content": prompt},
                    ],
                    "temperature": 0,
                    "max_tokens": 500,
                }
            response = http_json(
                endpoint, payload=payload,
                api_key=route["api_key"],
                timeout=60,
                retries=1,
            )
            parsed = _response_object(response)
            resolved = _validated_english_retrieval(parsed)
            audit["attempts"].append({
                **route_audit, "ok": True, "response_id": response.get("id"),
            })
            audit.update({
                **route_audit, "ok": True,
                "response_id": response.get("id"),
            })
            return resolved, audit
        except Exception as error:
            audit["attempts"].append({
                **route_audit, "ok": False, "error": str(error)[:500],
            })
    audit["error"] = str(audit["attempts"][-1]["error"])
    return {}, audit


def resolve_retrieval_seed(
    context: PipelineContext,
    route: ProductSourceRoute,
    config: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Return query text in the selected collection source's language and cache its audit."""

    cache_path = context.output_dir / "retrieval_seed.json"
    fingerprint = _fingerprint(context, route)
    draft = _load_draft(getattr(context, "product_draft_path", None))
    if draft and "_preparation" in draft.form_data:
        from app.product_preparation import preparation_block_current

        saved = draft.form_data["_preparation"]
        value = (saved.get("retrieval") or {}).get(route.language.value) or {}
        if (not preparation_block_current(draft, f"retrieval.{route.language.value}", context.template_key)
                or not all(_usable(value.get(key), route.language) for key in ("title", "core_phrase", "search_terms"))):
            raise RetrievalSeedError("导入准备的检索字段缺失或已过期，请在商品中修复；本次不重复调用翻译模型")
        resolved = {**value, "status": "resolved", "input_fingerprint": fingerprint,
                    "resolver_version": RETRIEVAL_SEED_VERSION, "source": route.source.value,
                    "language": route.language.value, "resolution_source": "ingestion_preparation",
                    "translation": {"called": False, "reused": True}}
        save_json(cache_path, resolved)
        return resolved
    if cache_path.is_file():
        try:
            cached = json.loads(cache_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            cached = {}
        if (
            isinstance(cached, dict) and cached.get("input_fingerprint") == fingerprint
            and cached.get("status") == "resolved"
            and _usable(cached.get("title"), route.language)
            and _usable(cached.get("core_phrase"), route.language)
        ):
            return cached

    from app.seed import extract_seed_content

    seed = extract_seed_content(
        context.seed_listing_path.read_text(encoding="utf-8-sig"), route.language,
    )
    draft = _load_draft(getattr(context, "product_draft_path", None))
    form_data = draft.form_data if draft and isinstance(draft.form_data, dict) else {}
    language_suffix = "zh" if route.language == ImageTextLanguage.ZH_CN else "en"

    keyword_candidates: list[object] = [
        form_data.get(route.search_keyword_field),
        *(_values(form_data.get(route.exact_queries_field))),
        draft.core_keyword.value if draft else "",
        draft.listing.search_terms.value if draft else "",
        seed.get(f"search_terms_{language_suffix}"),
        seed.get("search_terms"),
    ]
    title_candidates: list[object] = [
        form_data.get(route.title_field),
        draft.listing.english_title.value if draft and route.language == ImageTextLanguage.EN else "",
        form_data.get(f"title_{language_suffix}"),
        seed.get(f"title_{language_suffix}"),
        seed.get("title"),
    ]
    keyword = _first_usable(keyword_candidates, route.language)
    title = _first_usable(title_candidates, route.language)
    subtitle_value = str(draft.main_image_subtitle.value if draft else "").strip()
    default_subtitle = ProductDraft().main_image_subtitle.value
    if not subtitle_value or subtitle_value == default_subtitle:
        subtitle_value = str(form_data.get("main_image_subtitle") or "").strip()
    if subtitle_value == default_subtitle:
        subtitle_value = ""
    subtitle = _first_usable([subtitle_value], route.language)
    translation_audit: dict[str, Any] = {"called": False, "ok": True}
    alternate_queries = [
        value for raw in _values(form_data.get(route.exact_queries_field))
        if (value := _usable(raw, route.language))
    ][:3]
    source = "confirmed_source_fields"

    needs_main_translation = route.language == ImageTextLanguage.EN and not (keyword or title)
    needs_subtitle_translation = route.language == ImageTextLanguage.EN and _contains_cjk(subtitle_value)
    if needs_main_translation:
        chinese_title = _first_usable([
            form_data.get("title_zh"), seed.get("title_zh"),
            draft.title.value if draft else "",
        ], ImageTextLanguage.ZH_CN)
        chinese_facts = {
            "title": chinese_title,
            "attributes": str(form_data.get("attributes") or "")[:2500],
            "description": str(
                form_data.get("description_zh") or form_data.get("vision_source_description") or ""
            )[:1500],
        }
        if needs_subtitle_translation:
            chinese_facts["subtitle"] = subtitle_value[:500]
        translated, translation_audit = _translate_english_retrieval(chinese_facts, config or {})
        source = "translated_chinese_facts"
        if translated:
            title = translated["title"]
            keyword = translated["search_terms"]
            core_phrase = translated["core_phrase"]
            alternate_queries = translated.get("alternate_queries", [])
            if needs_subtitle_translation:
                subtitle = translated.get("subtitle_query", "")
                translation_audit["subtitle"] = {
                    "called": False, "shared_with_main": True, "ok": bool(subtitle),
                }
        else:
            core_phrase = ""
    else:
        core_phrase = ""

    if needs_subtitle_translation and not needs_main_translation:
        subtitle_facts = {"title": subtitle_value[:500], "attributes": "", "description": ""}
        # Keep a successful subtitle when unrelated English/source fields change.
        settings = config or {}
        subtitle_key = hashlib.sha256(json.dumps({
            "version": RETRIEVAL_SEED_VERSION, "facts": subtitle_facts,
            "config": {key: value for key, value in settings.items() if key in {
                "AIHUB_BASE_URL", "AIHUB_API_KEY", "AIHUB_TEXT_MODEL", "AIHUB_LIGHT_TEXT_MODEL",
                "AIHUB_TEXT_FALLBACK_MODELS", "AIHUB_TEXT_FALLBACK_BASE_URL",
                "AIHUB_TEXT_FALLBACK_API_KEY", "AIHUB_TEXT_FALLBACK_API_STYLE",
                "AIHUB_TEXT_FALLBACK_MODEL", "AIHUB_IMAGE_BASE_URL", "AIHUB_IMAGE_API_KEY",
                "AIHUB_VISION_PRIMARY_MODEL", "AIHUB_VISION_FALLBACK_MODEL",
            }},
        }, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
        subtitle_cache = context.output_dir / "retrieval_subtitle_translation.json"
        cached_subtitle = {}
        try:
            cached_subtitle = json.loads(subtitle_cache.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            pass
        if (isinstance(cached_subtitle, dict) and cached_subtitle.get("fingerprint") == subtitle_key
                and _usable(cached_subtitle.get("search_terms"), ImageTextLanguage.EN)):
            translated_subtitle = cached_subtitle
            subtitle_audit = {"called": False, "ok": True, "cached": True}
        else:
            translated_subtitle, subtitle_audit = _translate_english_retrieval(subtitle_facts, settings)
            if translated_subtitle:
                save_json(subtitle_cache, {
                    "fingerprint": subtitle_key, "search_terms": translated_subtitle["search_terms"],
                })
        translation_audit["subtitle"] = subtitle_audit
        subtitle = translated_subtitle.get("search_terms", "")

    title = title or keyword
    keyword = keyword or title
    if not core_phrase and keyword:
        # Short, explicit search phrases already contain the product identity.
        # The title heuristic keeps only the last two words and can erase that subject.
        if route.language == ImageTextLanguage.EN and 2 <= len(keyword.split()) <= 6:
            core_phrase = keyword
        else:
            core_phrase = extract_core_phrase(keyword, route.language)

    if not title or not core_phrase:
        failed = {
            "status": "failed", "input_fingerprint": fingerprint,
            "resolver_version": RETRIEVAL_SEED_VERSION,
            "source": route.source.value, "language": route.language.value,
            "translation": translation_audit,
        }
        save_json(cache_path, failed)
        detail = str(translation_audit.get("error") or "没有可用的来源语言标题或检索词")
        raise RetrievalSeedError(
            f"{route.source.value} 候选采集需要 {route.language.value} 检索词；{detail}"
        )

    resolved = {
        "status": "resolved", "input_fingerprint": fingerprint,
        "resolver_version": RETRIEVAL_SEED_VERSION,
        "source": route.source.value, "language": route.language.value,
        "title": title, "search_terms": keyword,
        "subtitle_query": subtitle, "core_phrase": core_phrase,
        "alternate_queries": alternate_queries,
        "resolution_source": source, "translation": translation_audit,
    }
    save_json(cache_path, resolved)
    return resolved
