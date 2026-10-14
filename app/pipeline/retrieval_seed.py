"""Resolve source-language retrieval text independently from publication copy."""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any

from app.domain.contracts import ImageTextLanguage, ProductDraft
from app.http_client import http_json
from app.io_utils import save_json
from app.pipeline.context import PipelineContext
from app.pipeline.search import extract_core_phrase
from app.product_sources.routing import ProductSourceRoute


class RetrievalSeedError(RuntimeError):
    """The selected source cannot be queried from the available product facts."""


_LOCAL_ENGLISH_TERMS = (
    ("3d打印", "3D printed"),
    ("风车小屋", "windmill house"),
    ("可动关节龙", "articulated dragon toy"),
    ("关节龙", "articulated dragon toy"),
    ("可动龙", "articulated dragon toy"),
    ("机械龙", "mechanical dragon model"),
    ("机械昆虫", "mechanical insect model"),
    ("动物模型", "animal model"),
    ("人物模型", "character model"),
    ("机械模型", "mechanical model"),
    ("拼装模型", "assembly model"),
    ("建筑模型", "architectural model"),
    ("火箭模型", "rocket model"),
    ("机器人模型", "robot model"),
    ("恐龙模型", "dinosaur model"),
    ("微缩场景", "miniature scene"),
    ("沙盘模型", "diorama model"),
    ("建筑摆件", "architectural decor"),
    ("动物摆件", "animal figurine"),
    ("人物摆件", "character figurine"),
    ("桌面建筑摆件", "architectural desk decor"),
    ("桌面摆件", "desk decor"),
    ("解压玩具", "fidget toy"),
    ("益智玩具", "puzzle toy"),
    ("拼装玩具", "assembly toy"),
    ("多肉植物花盆", "succulent planter"),
    ("多肉花盆", "succulent planter"),
    ("笔筒收纳盒", "pen holder organizer"),
    ("笔筒", "pen holder"),
    ("首饰盒", "jewelry box"),
    ("耳机支架", "headphone stand"),
    ("手机支架", "phone stand"),
    ("平板支架", "tablet stand"),
    ("游戏手柄支架", "controller stand"),
    ("书挡", "bookend"),
    ("灯罩", "lamp shade"),
    ("小夜灯", "night light"),
    ("氛围灯", "ambient lamp"),
    ("杯垫", "coaster"),
    ("钥匙扣", "keychain"),
    ("冰箱贴", "fridge magnet"),
    ("花瓶", "vase"),
    ("香薰座", "incense holder"),
    ("烛台", "candle holder"),
    ("收纳托盘", "organizer tray"),
    ("万圣节南瓜灯", "Halloween pumpkin lamp"),
    ("万圣节摆件", "Halloween decor"),
    ("圣诞树摆件", "Christmas tree decor"),
    ("圣诞摆件", "Christmas decor"),
    ("复活节彩蛋", "Easter egg decor"),
    ("龙蛋", "dragon egg decor"),
    ("城堡", "castle model"),
    ("机器人", "robot model"),
    ("火箭", "rocket model"),
    ("恐龙", "dinosaur model"),
    ("保温旅行杯", "insulated travel tumbler"),
    ("保温杯", "insulated tumbler"),
    ("旅行杯", "travel tumbler"),
    ("水杯", "water bottle"),
    ("收纳盒", "organizer box"),
    ("置物架", "storage rack"),
    ("手机壳", "phone case"),
    ("充电器", "charger"),
    ("数据线", "charging cable"),
    ("花盆", "planter"),
    ("台灯", "desk lamp"),
    ("玩具", "toy"),
    ("模型", "model"),
    ("摆件", "decor"),
    ("支架", "stand"),
    ("挂钩", "hook"),
)

_LOCAL_CATEGORY_RULES = (
    (("风车小屋",), "windmill house model"),
    (("可动关节龙",), "articulated dragon toy"),
    (("关节龙",), "articulated dragon toy"),
    (("可动龙",), "articulated dragon toy"),
    (("机械龙",), "mechanical dragon model"),
    (("机械昆虫",), "mechanical insect model"),
    (("火箭模型",), "rocket model"),
    (("机器人模型",), "robot model"),
    (("恐龙模型",), "dinosaur model"),
    (("动物模型",), "animal model"),
    (("人物模型",), "character model"),
    (("机械模型",), "mechanical model"),
    (("拼装模型",), "assembly model"),
    (("建筑模型",), "architectural model"),
    (("沙盘模型",), "diorama model"),
    (("微缩场景",), "miniature scene model"),
    (("机器人", "摆件"), "robot desk decor"),
    (("火箭", "摆件"), "rocket desk decor"),
    (("恐龙", "摆件"), "dinosaur desk decor"),
    (("桌面建筑摆件",), "architectural desk decor"),
    (("建筑摆件",), "architectural decor"),
    (("动物摆件",), "animal figurine"),
    (("人物摆件",), "character figurine"),
    (("桌面摆件",), "desk decor"),
    (("解压玩具",), "fidget toy"),
    (("益智玩具",), "puzzle toy"),
    (("拼装玩具",), "assembly toy"),
    (("多肉植物花盆",), "succulent planter"),
    (("多肉花盆",), "succulent planter"),
    (("笔筒收纳盒",), "pen holder organizer"),
    (("笔筒",), "pen holder"),
    (("首饰盒",), "jewelry box"),
    (("耳机支架",), "headphone stand"),
    (("手机支架",), "phone stand"),
    (("平板支架",), "tablet stand"),
    (("游戏手柄支架",), "controller stand"),
    (("书挡",), "bookend"),
    (("灯罩",), "lamp shade"),
    (("小夜灯",), "night light"),
    (("氛围灯",), "ambient lamp"),
    (("杯垫",), "coaster"),
    (("钥匙扣",), "keychain"),
    (("冰箱贴",), "fridge magnet"),
    (("香薰座",), "incense holder"),
    (("烛台",), "candle holder"),
    (("收纳托盘",), "organizer tray"),
    (("万圣节南瓜灯",), "Halloween pumpkin lamp"),
    (("万圣节摆件",), "Halloween decor"),
    (("圣诞树摆件",), "Christmas tree decor"),
    (("圣诞摆件",), "Christmas decor"),
    (("复活节彩蛋",), "Easter egg decor"),
    (("龙蛋",), "dragon egg decor"),
    (("3d打印", "模型"), "3D printed model"),
    (("3d打印", "玩具"), "3D printed toy"),
    (("3d打印", "摆件"), "3D printed decor"),
    (("保温旅行杯",), "insulated travel tumbler"),
    (("保温杯",), "insulated tumbler"),
    (("旅行杯",), "travel tumbler"),
    (("水杯",), "water bottle"),
    (("收纳盒",), "organizer box"),
    (("置物架",), "storage rack"),
    (("手机壳",), "phone case"),
    (("充电器",), "charger"),
    (("数据线",), "charging cable"),
    (("花盆",), "planter"),
    (("台灯",), "desk lamp"),
    (("支架",), "stand"),
    (("挂钩",), "hook"),
)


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


def _local_english_retrieval(facts: dict[str, Any]) -> tuple[dict[str, str], dict[str, Any]]:
    """Resolve common physical-product categories locally before considering a model call."""

    title_source = str(facts.get("title") or "").lower()
    all_source = " ".join(str(value or "") for value in facts.values()).lower()
    core_phrase = ""
    category_source = ""
    for source_name, source_text in (("title", title_source), ("all_facts", all_source)):
        core_phrase = next((
            english for required, english in _LOCAL_CATEGORY_RULES
            if all(term in source_text for term in required)
        ), "")
        if core_phrase:
            category_source = source_name
            break

    matched: list[str] = []
    matched_chinese: list[str] = []
    for chinese, english in _LOCAL_ENGLISH_TERMS:
        if chinese not in all_source or any(chinese in selected for selected in matched_chinese):
            continue
        matched_chinese.append(chinese)
        if english not in matched:
            matched.append(english)
    audit: dict[str, Any] = {
        "called": False,
        "ok": bool(core_phrase),
        "strategy": "local_category_glossary",
        "matched_terms": matched,
        "category_source": category_source or None,
    }
    if not core_phrase:
        return {}, audit
    title = " ".join(matched) or core_phrase
    return {
        "title": title,
        "core_phrase": core_phrase,
        "search_terms": " ".join(dict.fromkeys((core_phrase, *matched))),
    }, audit


def _fingerprint(context: PipelineContext, route: ProductSourceRoute) -> str:
    digest = hashlib.sha256()
    digest.update(route.source.value.encode("utf-8"))
    digest.update(route.language.value.encode("utf-8"))
    for path in (context.seed_listing_path, getattr(context, "product_draft_path", None)):
        if path and path.is_file():
            digest.update(path.read_bytes())
    return digest.hexdigest()


def _load_draft(path: Path | None) -> ProductDraft | None:
    if path is None or not path.is_file():
        return None
    return ProductDraft.model_validate_json(path.read_text(encoding="utf-8"))


def _translate_english_retrieval(
    facts: dict[str, Any], config: dict[str, str],
) -> tuple[dict[str, str], dict[str, Any]]:
    """Create a narrow Amazon retrieval phrase without rewriting publication copy."""

    base_url = (config.get("AIHUB_BASE_URL") or config.get("AIHUB_IMAGE_BASE_URL") or "").rstrip("/")
    api_key = config.get("AIHUB_API_KEY") or config.get("AIHUB_IMAGE_API_KEY") or ""
    model = (config.get("AIHUB_LIGHT_TEXT_MODEL") or config.get("AIHUB_TEXT_MODEL") or "").strip()
    audit: dict[str, Any] = {"called": False, "ok": False, "model": model or None}
    if not base_url or not api_key or not model:
        audit["error"] = "英文检索词转换服务未配置"
        return {}, audit

    prompt = (
        "Convert the following Chinese ecommerce facts into literal English retrieval text for Amazon product "
        "search. Do not invent a brand, material, dimensions, functions, or bundle contents. Return one JSON "
        "object with exactly these string keys: title, core_phrase, search_terms. title is a natural literal "
        "product title; core_phrase is a concise 2-6 word physical product category; search_terms is a concise "
        "English query. Use only ASCII English letters, digits, spaces, and ordinary punctuation.\nFacts: "
        + json.dumps(facts, ensure_ascii=False)
    )
    audit["called"] = True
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
                "max_tokens": 500,
            },
            api_key=api_key,
            timeout=60,
            retries=0,
        )
        parsed = _response_object(response)
        resolved = {
            key: _usable(parsed.get(key), ImageTextLanguage.EN)
            for key in ("title", "core_phrase", "search_terms")
        }
        if not resolved["title"] or not resolved["core_phrase"]:
            raise ValueError("转换结果缺少英文 title 或 core_phrase")
        if not resolved["search_terms"]:
            resolved["search_terms"] = resolved["core_phrase"]
        audit.update({"ok": True, "response_id": response.get("id")})
        return resolved, audit
    except Exception as error:
        audit["error"] = str(error)[:500]
        return {}, audit


def resolve_retrieval_seed(
    context: PipelineContext,
    route: ProductSourceRoute,
    config: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Return query text in the selected collection source's language and cache its audit."""

    cache_path = context.output_dir / "retrieval_seed.json"
    fingerprint = _fingerprint(context, route)
    if cache_path.is_file():
        cached = json.loads(cache_path.read_text(encoding="utf-8"))
        if (
            cached.get("input_fingerprint") == fingerprint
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
    translation_audit: dict[str, Any] = {"called": False, "ok": True}
    source = "confirmed_source_fields"

    if route.language == ImageTextLanguage.EN and not (keyword or title):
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
        translated, translation_audit = _local_english_retrieval(chinese_facts)
        if translated:
            source = "local_chinese_glossary"
        else:
            translated, translation_audit = _translate_english_retrieval(chinese_facts, config or {})
            source = "translated_chinese_facts"
        if translated:
            title = translated["title"]
            keyword = translated["search_terms"]
            core_phrase = translated["core_phrase"]
        else:
            core_phrase = ""
    else:
        core_phrase = ""

    title = title or keyword
    keyword = keyword or title
    if not core_phrase and keyword:
        core_phrase = extract_core_phrase(keyword, route.language)

    if not title or not core_phrase:
        failed = {
            "status": "failed", "input_fingerprint": fingerprint,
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
        "source": route.source.value, "language": route.language.value,
        "title": title, "search_terms": keyword, "core_phrase": core_phrase,
        "resolution_source": source, "translation": translation_audit,
    }
    save_json(cache_path, resolved)
    return resolved
