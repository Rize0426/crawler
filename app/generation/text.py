"""通过已配置的文案服务生成结构化 Listing。"""

from __future__ import annotations

import json
import re
from typing import Any
from urllib.parse import urlsplit

from app.config import text_api_endpoint
from app.http_client import http_json
from app.models import Product
from app.domain.contracts import ImageTextLanguage


_PACKAGE_DIMENSION_PATTERN = re.compile(
    r"(?:package|packaging|shipping|carton|包装|包裹|外箱|运输)"
    r"[^\r\n.!?。！？]{0,24}(?:dimensions?|size|length|width|height|尺寸|长度|宽度|高度)",
    re.I,
)
_COLOR_CHOICE_PATTERNS = (
    re.compile(r"(?:choose|select|pick)\s+(?:a\s+)?(?:color|colour|colorway)", re.I),
    re.compile(r"(?:available|offered|comes?)\s+in\s+(?:\w+\s+){0,3}(?:colors?|colours?|colorways?)", re.I),
    re.compile(r"(?:colors?|colours?|colorways?)\s+(?:available|to choose|options?)", re.I),
    re.compile(r"(?:选择|可选|任选|挑选).{0,8}(?:颜色|配色)", re.S),
    re.compile(r"(?:颜色|配色).{0,8}(?:可选|任选|供选择|选项)", re.S),
    re.compile(r"提供.{0,8}(?:种|款)?(?:颜色|配色)", re.S),
)
_FIXED_COLOR_COMBINATION_PATTERN = re.compile(
    r"(?:fixed|single).{0,80}(?:combination|composition)"
    r"|(?:composed|made up)\s+of.{0,40}(?:colors?|colours?)"
    r"|color[- ]blocked|multicolou?r|组成色|固定配色|颜色组合|配色组合|拼色",
    re.I | re.S,
)


def _listing_text(listing: dict[str, Any]) -> str:
    """只汇总面向消费者的文案字段，供语义合同检查。"""

    values = [listing.get("title"), listing.get("description")]
    values.extend(listing.get("bullet_points") or [])
    return "\n".join(str(value) for value in values if value not in (None, ""))


def generation_contract_violations(
    listing: dict[str, Any], generation_facts: dict[str, Any] | None = None,
) -> list[str]:
    """校验生成结构和文案没有把商品尺寸/组成色改写成包装或可选变体。"""

    facts = generation_facts or {}
    colors = [str(value).strip() for value in facts.get("component_colors", []) if str(value).strip()]
    single_sku_fixed_colors = int(facts.get("sku_count") or 0) == 1 and bool(colors)
    violations: list[str] = []

    def inspect(value: Any, path: str = "") -> None:
        if isinstance(value, dict):
            for key, item in value.items():
                normalized = re.sub(r"[^a-z0-9]+", "_", str(key).lower()).strip("_")
                item_path = f"{path}.{key}" if path else str(key)
                if normalized in {
                    "package_dimensions", "packaging_dimensions", "shipping_dimensions", "carton_dimensions",
                    "package_length", "package_width", "package_height",
                }:
                    violations.append(f"{item_path} 生成了无来源的包装/运输尺寸")
                if single_sku_fixed_colors and normalized in {
                    "color_options", "colour_options", "available_colors", "available_colours",
                    "color_variants", "colour_variants", "variants",
                } and item not in (None, "", [], {}):
                    violations.append(f"{item_path} 把固定组成色转换成了可选颜色或变体")
                if single_sku_fixed_colors and normalized == "skus" and isinstance(item, list) and len(item) != 1:
                    violations.append(f"{item_path} 为单一 SKU 生成了额外 SKU")
                inspect(item, item_path)
        elif isinstance(value, list):
            for index, item in enumerate(value):
                inspect(item, f"{path}.{index}" if path else str(index))

    inspect(listing)
    copy = _listing_text(listing)
    if _PACKAGE_DIMENSION_PATTERN.search(copy):
        violations.append("文案将商品本体尺寸表述为包装、外箱或运输尺寸")
    # Explicit absence of options must not be mistaken for an offer of options.
    choice_copy = re.sub(
        r"\bno\s+(?:selectable\s+)?colou?r(?:way)?s?\s+options?\b"
        r"|\bwithout\s+(?:selectable\s+)?colou?r(?:way)?s?\s+options?\b"
        r"|(?:无|没有|不提供)(?:可选)?(?:颜色|配色)(?:选项)?",
        "", copy, flags=re.I,
    )
    if single_sku_fixed_colors and any(pattern.search(choice_copy) for pattern in _COLOR_CHOICE_PATTERNS):
        violations.append("文案暗示消费者可以选择颜色或配色")
    if single_sku_fixed_colors:
        lowered = copy.casefold()
        missing_colors = [color for color in colors if color.casefold() not in lowered]
        if all(color.isascii() for color in colors) and missing_colors:
            violations.append("文案未完整描述组成色：" + "、".join(missing_colors))
        if len(colors) > 1 and not _FIXED_COLOR_COMBINATION_PATTERN.search(copy):
            violations.append("文案未明确说明这些颜色属于同一商品的固定组合")
    return list(dict.fromkeys(violations))


def generation_contract_text(generation_facts: dict[str, Any] | None = None) -> str:
    """把稳定事实写入模型合同；字段缺失时仍禁止凭空生成包装尺寸。"""

    facts = generation_facts or {}
    colors = [str(value).strip() for value in facts.get("component_colors", []) if str(value).strip()]
    lines = [
        "Dimensions: form dimensions describe the product itself, not packaging, carton, or shipping dimensions.",
        "Do not infer or generate packaging dimensions when no independent packaging dimensions were supplied.",
    ]
    if int(facts.get("sku_count") or 0) == 1 and colors:
        lines.extend((
            "Color and SKU: this product has exactly one SKU.",
            f"The fixed product is composed of these colors: {', '.join(colors)}.",
            "Describe them only as one fixed color combination. Do not create color options, selectable colorways, variants, extra SKUs, or instructions to choose a color.",
        ))
    return "\n".join(f"- {line}" for line in lines)


def extract_json_object(text: str) -> dict[str, Any] | None:
    """从普通文本或代码块形式的模型响应中提取 JSON 对象。"""

    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", text.strip(), flags=re.I | re.S)
    try:
        value = json.loads(cleaned)
        return value if isinstance(value, dict) else None
    except json.JSONDecodeError:
        match = re.search(r"\{.*\}", cleaned, re.S)
        if not match:
            return None
        try:
            value = json.loads(match.group(0))
            return value if isinstance(value, dict) else None
        except json.JSONDecodeError:
            return None


def _response_text(response: dict[str, Any]) -> str:
    """Read model text from either Chat Completions or Responses API output."""

    direct = response.get("output_text")
    if isinstance(direct, str) and direct.strip():
        return direct
    choices = response.get("choices")
    if isinstance(choices, list) and choices and isinstance(choices[0], dict):
        message = choices[0].get("message")
        if isinstance(message, dict) and isinstance(message.get("content"), str):
            return message["content"]
    texts: list[str] = []
    for item in response.get("output", []):
        if not isinstance(item, dict) or not isinstance(item.get("content"), list):
            continue
        texts.extend(
            str(part.get("text") or "")
            for part in item["content"]
            if isinstance(part, dict) and part.get("type") == "output_text"
        )
    return "".join(texts)


def listing_fallback(seed: dict[str, str]) -> dict[str, Any]:
    """优化文案不可用时，根据初始样例生成可追溯的本地草稿。"""

    return {
        "title": seed["title"],
        "bullet_points": [
            re.sub(r"^\d+\.\s*", "", line)
            for line in seed["bullets"].splitlines()
            if line.strip()
        ][:5],
        "description": seed["description"],
        "search_terms": seed["search_terms"],
    }


def optimize_listing(
    config: dict[str, str], seed: dict[str, str], asset_guide: str, top_products: list[Product],
    generation_facts: dict[str, Any] | None = None,
    target_language: ImageTextLanguage | str = ImageTextLanguage.EN,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """生成原创 Listing 文案，并返回服务调用审计信息。"""
    from app.config import normalize_model_config, text_api_style

    config = normalize_model_config(config)

    fallback = listing_fallback(seed)
    base_url = config.get("AIHUB_BASE_URL", "").rstrip("/")
    api_key = config.get("AIHUB_API_KEY", "")
    primary_model = config.get("AIHUB_TEXT_MODEL", "").strip()
    if not base_url or not api_key or not primary_model:
        return fallback, {"ok": False, "fallback": True, "error": "Incomplete text API configuration"}
    routes = [{
        "channel": "primary", "base_url": base_url, "api_key": api_key, "model": primary_model,
        "api_style": text_api_style(config),
    }]
    same_channel_models = list(dict.fromkeys(
        value.strip() for value in config.get("AIHUB_TEXT_FALLBACK_MODELS", "").split(",")
        if value.strip() and value.strip() != primary_model
    ))
    routes.extend({
        "channel": "same_channel_fallback", "base_url": base_url, "api_key": api_key, "model": model,
        "api_style": text_api_style(config),
    } for model in same_channel_models)
    alternate_model = config.get("AIHUB_TEXT_FALLBACK_MODEL", "").strip()
    explicit_alternate_base = config.get("AIHUB_TEXT_FALLBACK_BASE_URL", "").rstrip("/")
    alternate_base = (explicit_alternate_base or config.get("AIHUB_IMAGE_BASE_URL") or "").rstrip("/")
    alternate_key = config.get("AIHUB_TEXT_FALLBACK_API_KEY") or config.get("AIHUB_IMAGE_API_KEY") or ""
    alternate_style = config.get("AIHUB_TEXT_FALLBACK_API_STYLE", "").strip().lower() or (
        "chat_completions" if explicit_alternate_base else "responses"
    )
    if alternate_model and alternate_base and alternate_key:
        routes.append({
            "channel": "alternate_fallback", "base_url": alternate_base,
            "api_key": alternate_key, "model": alternate_model, "api_style": alternate_style,
        })
    references = [
        {
            "asin": item.asin,
            "title": item.title,
            "bullet_points": item.bullet_text[:1600],
            "description": item.description[:1200],
            "aplus_reference": item.aplus_text[:1200],
        }
        for item in top_products
    ]
    language = ImageTextLanguage(target_language)
    publication_instruction = (
        "Create original Simplified Chinese ecommerce copy for a Douyin/Miaoshou import. "
        "All consumer-facing copy must be Simplified Chinese; preserve brands, model numbers, values, and units exactly."
        if language == ImageTextLanguage.ZH_CN else
        "Optimize an original Amazon US listing after market research and detail-image planning. "
        "All consumer-facing copy must be English."
    )
    length_instruction = (
        "Keep the title clear and suitable for a Chinese marketplace; keep each bullet concise."
        if language == ImageTextLanguage.ZH_CN else
        "Keep title at 30-150 characters and each bullet concise."
    )
    prompt = f"""{publication_instruction}
Return JSON only with keys title, bullet_points (exactly 5 strings), description, search_terms.
Use only confirmed seed facts. Do not copy phrases, brands, claims, certifications, age ranges,
included accessories, or materials from competitors. {length_instruction}
Do not use promotional superlatives that cannot be substantiated.

Confirmed seed content:
{json.dumps(seed, ensure_ascii=False)}

Confirmed asset guide:
{asset_guide}

Current public-signal Top 10 detail references:
{json.dumps(references, ensure_ascii=False)}

Mandatory generation contract:
{generation_contract_text(generation_facts)}
"""
    attempts: list[dict[str, Any]] = []
    for route in routes:
        model = route["model"]
        endpoint_path = "/chat/completions"
        endpoint = route["base_url"]
        try:
            api_style = route.get("api_style", "chat_completions")
            endpoint = text_api_endpoint(route["base_url"], api_style)
            endpoint_path = "/responses" if api_style == "responses" else "/chat/completions"
            correction = ""
            for contract_attempt in range(2):
                request_prompt = prompt + correction
                if api_style == "responses":
                    payload = {
                        "model": model,
                        "input": [
                            {"role": "system", "content": [{
                                "type": "input_text",
                                "text": f"Return one valid JSON object only. Target language: {language.value}.",
                            }]},
                            {"role": "user", "content": [{
                                "type": "input_text", "text": request_prompt,
                            }]},
                        ],
                    }
                else:
                    payload = {
                        "model": model,
                        "messages": [
                            {
                                "role": "system",
                                "content": f"Return one valid JSON object only. Target language: {language.value}.",
                            },
                            {"role": "user", "content": request_prompt},
                        ],
                        "temperature": 0.25,
                    }
                response = http_json(
                    endpoint, payload=payload,
                    api_key=route["api_key"],
                    timeout=240,
                )
                content = _response_text(response)
                parsed = extract_json_object(content)
                if not parsed or not isinstance(parsed.get("bullet_points"), list):
                    raise RuntimeError("Text model did not return the required JSON structure")
                if len(parsed["bullet_points"]) != 5:
                    raise RuntimeError("Text model did not return exactly five bullet points")
                violations = generation_contract_violations(parsed, generation_facts)
                if not violations:
                    attempts.append({
                        "channel": route["channel"], "model": model, "ok": True,
                        "endpoint": endpoint_path, "contract_correction": bool(contract_attempt),
                        "api_host": urlsplit(route["base_url"]).hostname,
                        "request_path": urlsplit(endpoint).path,
                        "response_id": response.get("id"),
                    })
                    return parsed, {
                        "ok": True,
                        "endpoint": endpoint_path,
                        "channel": route["channel"],
                        "api_host": urlsplit(route["base_url"]).hostname,
                        "request_path": urlsplit(endpoint).path,
                        "model": response.get("model", model),
                        "response_id": response.get("id"),
                        "attempts": attempts,
                        "fallback": False,
                        "contract_valid": True,
                        "contract_corrections": contract_attempt,
                    }
                if contract_attempt == 1:
                    raise RuntimeError("Generation contract failed after correction: " + "; ".join(violations))
                correction = (
                    "\n\nThe previous JSON response was:\n" + content
                    + "\nThe JSON violates the mandatory generation contract. Correct it and return the full JSON only. "
                    "Violations: " + "; ".join(violations)
                )
        except Exception as error:
            attempts.append({
                "channel": route["channel"], "model": model,
                "endpoint": endpoint_path,
                "api_host": urlsplit(route["base_url"]).hostname,
                "request_path": urlsplit(endpoint).path,
                "ok": False, "error": str(error)[:500],
            })
    return fallback, {
        "ok": False,
        "fallback": True,
        "error": "All configured text models failed",
        "attempts": attempts,
    }


generate_listing = optimize_listing
