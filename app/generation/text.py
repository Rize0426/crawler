"""通过已配置的文案服务生成结构化 Listing。"""

from __future__ import annotations

import json
import re
from typing import Any

from app.http_client import http_json
from app.models import Product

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
    config: dict[str, str], seed: dict[str, str], asset_guide: str, top_products: list[Product]
) -> tuple[dict[str, Any], dict[str, Any]]:
    """生成原创 Listing 文案，并返回服务调用审计信息。"""

    fallback = listing_fallback(seed)
    base_url = config.get("AIHUB_BASE_URL", "").rstrip("/")
    api_key = config.get("AIHUB_API_KEY", "")
    primary_model = config.get("AIHUB_TEXT_MODEL", "").strip()
    if not base_url or not api_key or not primary_model:
        return fallback, {"ok": False, "fallback": True, "error": "Incomplete text API configuration"}
    routes = [{
        "channel": "primary", "base_url": base_url, "api_key": api_key, "model": primary_model,
    }]
    same_channel_models = list(dict.fromkeys(
        value.strip() for value in config.get("AIHUB_TEXT_FALLBACK_MODELS", "").split(",")
        if value.strip() and value.strip() != primary_model
    ))
    routes.extend({
        "channel": "same_channel_fallback", "base_url": base_url, "api_key": api_key, "model": model,
    } for model in same_channel_models)
    alternate_model = config.get("AIHUB_TEXT_FALLBACK_MODEL", "").strip()
    alternate_base = (
        config.get("AIHUB_TEXT_FALLBACK_BASE_URL") or config.get("AIHUB_IMAGE_BASE_URL") or ""
    ).rstrip("/")
    alternate_key = config.get("AIHUB_TEXT_FALLBACK_API_KEY") or config.get("AIHUB_IMAGE_API_KEY") or ""
    if alternate_model and alternate_base and alternate_key:
        # 备用文本通道可以复用独立生图服务的地址和密钥，但仍调用文本模型。
        routes.append({
            "channel": "alternate_fallback", "base_url": alternate_base,
            "api_key": alternate_key, "model": alternate_model,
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
    prompt = f"""Optimize an original Amazon US listing after market research and detail-image planning.
Return JSON only with keys title, bullet_points (exactly 5 strings), description, search_terms.
Use only confirmed seed facts. Do not copy phrases, brands, claims, certifications, age ranges,
included accessories, or materials from competitors. Keep title at 30-150 characters and each
bullet concise. Do not use promotional superlatives that cannot be substantiated.

Confirmed seed content:
{json.dumps(seed, ensure_ascii=False)}

Confirmed asset guide:
{asset_guide}

Current public-signal Top 10 detail references:
{json.dumps(references, ensure_ascii=False)}
"""
    attempts: list[dict[str, Any]] = []
    for route in routes:
        model = route["model"]
        try:
            response = http_json(
                f"{route['base_url']}/chat/completions",
                payload={
                    "model": model,
                    "messages": [
                        {"role": "system", "content": "Return one valid JSON object only."},
                        {"role": "user", "content": prompt},
                    ],
                    "temperature": 0.25,
                },
                api_key=route["api_key"],
                timeout=240,
            )
            content = response["choices"][0]["message"]["content"]
            parsed = extract_json_object(content)
            if not parsed or not isinstance(parsed.get("bullet_points"), list):
                raise RuntimeError("Text model did not return the required JSON structure")
            if len(parsed["bullet_points"]) != 5:
                raise RuntimeError("Text model did not return exactly five bullet points")
            attempts.append({"channel": route["channel"], "model": model, "ok": True})
            return parsed, {
                "ok": True,
                "endpoint": "/chat/completions",
                "channel": route["channel"],
                "model": response.get("model", model),
                "response_id": response.get("id"),
                "attempts": attempts,
                "fallback": False,
            }
        except Exception as error:
            attempts.append({
                "channel": route["channel"], "model": model,
                "ok": False, "error": str(error)[:500],
            })
    return fallback, {
        "ok": False,
        "endpoint": "/chat/completions",
        "fallback": True,
        "error": "All configured text models failed",
        "attempts": attempts,
    }


generate_listing = optimize_listing
