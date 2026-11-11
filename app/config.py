"""读取本机环境变量并校验外部服务配置。"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

DEFAULT_ES_URL = ""
OSS_REQUIRED_KEYS = (
    "OSS_ACCESS_KEY_ID",
    "OSS_ACCESS_KEY_SECRET",
    "OSS_BUCKET_NAME",
    "OSS_ENDPOINT",
)
# 视觉描述使用可访问的通用模型；生图模型由 AIHUB_IMAGE_MODEL 独立配置。
DEFAULT_VISION_DESCRIPTION_MODELS = ("gpt-5.6-sol", "gpt-5.5")

MODEL_ENV_ALIASES = {
    "PRODUCT_AI_BASE_URL": "AIHUB_PRODUCT_PROCESSING_BASE_URL",
    "PRODUCT_AI_API_KEY": "AIHUB_PRODUCT_PROCESSING_API_KEY",
    "PRODUCT_AI_MODEL": "AIHUB_PRODUCT_PROCESSING_MODEL",
    "PRODUCT_AI_API_STYLE": "AIHUB_PRODUCT_PROCESSING_API_STYLE",
    "IMAGE_AI_BASE_URL": "AIHUB_IMAGE_BASE_URL",
    "IMAGE_AI_API_KEY": "AIHUB_IMAGE_API_KEY",
    "IMAGE_AI_MODEL": "AIHUB_IMAGE_MODEL",
    "IMAGE_AI_FALLBACK_MODEL": "AIHUB_IMAGE_FALLBACK_MODEL",
    "IMAGE_AI_QUALITY": "AIHUB_IMAGE_QUALITY",
    "IMAGE_AI_TIMEOUT": "AIHUB_IMAGE_TIMEOUT",
    "IMAGE_AI_RETRIES": "AIHUB_IMAGE_RETRIES",
    "PRODUCT_PREPARATION_ENABLED": "AIHUB_UNIFIED_PREPARATION",
    "EXTERNAL_REFERENCES_ENABLED": "AIHUB_EXTERNAL_REFERENCES_ENABLED",
    "SUBJECT_REVIEW_PROVIDER": "AIHUB_SUBJECT_REVIEW_PROVIDER",
    "REFERENCE_REVIEW_PROVIDER": "AIHUB_REFERENCE_REVIEW_PROVIDER",
}


def normalize_model_config(config: dict[str, str]) -> dict[str, str]:
    """Prefer role-based names, retaining old deployments and explicit legacy routes."""
    values = dict(config)
    for canonical, legacy in MODEL_ENV_ALIASES.items():
        if values.get(canonical, "").strip():
            values[legacy] = values[canonical]
    for legacy, product in (
        ("AIHUB_BASE_URL", "AIHUB_PRODUCT_PROCESSING_BASE_URL"),
        ("AIHUB_API_KEY", "AIHUB_PRODUCT_PROCESSING_API_KEY"),
        ("AIHUB_TEXT_MODEL", "AIHUB_PRODUCT_PROCESSING_MODEL"),
    ):
        if not values.get(legacy, "").strip() and values.get(product, "").strip():
            values[legacy] = values[product]
    return values


def load_dotenv(path: Path) -> dict[str, str]:
    """读取 KEY=VALUE 配置，并允许进程环境变量覆盖同名值。"""

    values: dict[str, str] = {}
    if path.exists():
        for raw in path.read_text(encoding="utf-8-sig").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            values[key.strip()] = value.strip().strip('"').strip("'")
    for key, value in os.environ.items():
        if value:
            values[key] = value
    return normalize_model_config(values)


def configured_es_url(config: dict[str, str]) -> str:
    """返回配置中的 Elasticsearch 地址，避免在代码中写死内网地址。"""

    return config.get("AMAZON_ES_URL", "").strip()


def image_api_connection(config: dict[str, str]) -> tuple[str, str]:
    """返回生图与单图视觉描述共用的 API 地址和密钥。"""

    config = normalize_model_config(config)
    base_url = (config.get("AIHUB_IMAGE_BASE_URL") or config.get("AIHUB_BASE_URL") or "").strip()
    api_key = (config.get("AIHUB_IMAGE_API_KEY") or config.get("AIHUB_API_KEY") or "").strip()
    return base_url, api_key


def text_api_endpoint(base_url: str, api_style: str = "chat_completions") -> str:
    """Accept a gateway root or a complete text endpoint without duplicating its path."""

    suffixes = {"chat_completions": "/chat/completions", "responses": "/responses"}
    if api_style not in suffixes:
        raise ValueError(f"Unsupported text API style: {api_style}")
    base_url = base_url.strip().rstrip("/")
    if not base_url:
        raise ValueError("Text API URL is required")
    suffix = suffixes[api_style]
    if base_url.endswith(tuple(suffixes.values())):
        if not base_url.endswith(suffix):
            raise ValueError("Text API endpoint does not match the configured API style")
        return base_url
    return base_url + suffix


def text_api_style(config: dict[str, str]) -> str:
    config = normalize_model_config(config)
    explicit = config.get("AIHUB_TEXT_API_STYLE", "").strip().lower()
    if explicit:
        return explicit
    base = config.get("AIHUB_BASE_URL", "").rstrip("/")
    if base == config.get("AIHUB_PRODUCT_PROCESSING_BASE_URL", "").rstrip("/"):
        return config.get("AIHUB_PRODUCT_PROCESSING_API_STYLE", "").strip().lower() or (
            "responses" if base.endswith("/responses") else "chat_completions")
    return "chat_completions"


def vision_description_models(config: dict[str, str]) -> tuple[str, ...]:
    """按主模型、备用模型顺序返回单图视觉描述模型，并去除重复项。"""

    primary = config.get("AIHUB_VISION_PRIMARY_MODEL", "").strip() or DEFAULT_VISION_DESCRIPTION_MODELS[0]
    fallback = config.get("AIHUB_VISION_FALLBACK_MODEL", "").strip() or DEFAULT_VISION_DESCRIPTION_MODELS[1]
    return tuple(dict.fromkeys((primary, fallback)))

def unified_preparation_enabled(config: dict[str, str]) -> bool:
    config = normalize_model_config(config)
    return config.get("AIHUB_UNIFIED_PREPARATION", "false").strip().lower() in {"1", "true", "yes"}


def external_references_enabled(config: dict[str, str]) -> bool:
    config = normalize_model_config(config)
    return config.get("AIHUB_EXTERNAL_REFERENCES_ENABLED", "true").strip().lower() not in {"0", "false", "no"}


def product_processing_connection(config: dict[str, str]) -> tuple[str, str, str, str]:
    """One explicit connection for preparation and semantic comparison."""
    config = normalize_model_config(config)
    base = config.get("AIHUB_PRODUCT_PROCESSING_BASE_URL", "").strip()
    key = config.get("AIHUB_PRODUCT_PROCESSING_API_KEY", "").strip()
    if bool(base) != bool(key):
        raise ValueError("PRODUCT_PROCESSING_CONFIG: 请成对配置商品处理的独立地址和密钥")
    if not base:
        base, key = image_api_connection(config)
    if not base or not key:
        raise ValueError("PRODUCT_PROCESSING_CONFIG: 请配置商品处理 API 地址和密钥")
    inferred = "chat_completions" if base.rstrip("/").endswith("/chat/completions") else "responses"
    style = config.get("AIHUB_PRODUCT_PROCESSING_API_STYLE", "").strip().lower() or inferred
    return (text_api_endpoint(base, style), key,
            config.get("AIHUB_PRODUCT_PROCESSING_MODEL", "").strip() or "gpt-5.6-terra", style)


def product_processing_payload(model: str, content: list[dict[str, Any]], style: str) -> dict[str, Any]:
    if style == "responses":
        return {"model": model, "input": [{"role": "user", "content": content}]}
    converted = []
    for item in content:
        if item["type"] == "input_text":
            converted.append({"type": "text", "text": item["text"]})
        elif item["type"] == "input_image":
            converted.append({"type": "image_url", "image_url": {
                "url": item["image_url"], "detail": item.get("detail", "high"),
            }})
    return {"model": model, "messages": [{"role": "user", "content": converted}]}


def reference_review_connection(config: dict[str, str]) -> tuple[str, str, tuple[str, ...], str, str]:
    config = normalize_model_config(config)
    provider = config.get("AIHUB_REFERENCE_REVIEW_PROVIDER", "vision").strip().lower()
    if provider == "product_processing":
        endpoint, key, model, style = product_processing_connection(config)
        return endpoint, key, (model,), style, provider
    if provider != "vision":
        raise ValueError("AIHUB_REFERENCE_REVIEW_PROVIDER must be product_processing or vision")
    base, key = image_api_connection(config)
    return base.rstrip("/") + "/responses" if base else "", key, vision_description_models(config), "responses", "image_api"


def reference_review_available(config: dict[str, str]) -> bool:
    try:
        endpoint, key, *_ = reference_review_connection(config)
        return bool(endpoint and key)
    except ValueError:
        return False


def oss_is_configured(config: dict[str, str]) -> bool:
    """判断发起 OSS 请求所需的配置是否完整。"""

    return all(config.get(key, "").strip() for key in OSS_REQUIRED_KEYS)


def validate_service_config(
    config: dict[str, str],
    *,
    require_text: bool,
    require_image: bool,
    require_oss: bool,
    require_vision: bool = False,
) -> list[dict[str, Any]]:
    """返回已启用服务的脱敏预检错误和警告。"""

    config = normalize_model_config(config)
    issues: list[dict[str, Any]] = []

    def require(keys: tuple[str, ...], service: str) -> None:
        """记录指定服务缺少的必填配置键名，不记录配置值。"""

        missing = [key for key in keys if not config.get(key, "").strip()]
        if missing:
            issues.append({"level": "error", "area": service, "message": f"Missing configuration: {', '.join(missing)}"})

    if require_text:
        require(("AIHUB_BASE_URL", "AIHUB_API_KEY", "AIHUB_TEXT_MODEL"), "text_api")
        fallback_requested = any(config.get(key, "").strip() for key in (
            "AIHUB_TEXT_FALLBACK_BASE_URL", "AIHUB_TEXT_FALLBACK_API_KEY", "AIHUB_TEXT_FALLBACK_MODEL",
        ))
        if fallback_requested:
            fallback_base = config.get("AIHUB_TEXT_FALLBACK_BASE_URL") or config.get("AIHUB_IMAGE_BASE_URL")
            fallback_key = config.get("AIHUB_TEXT_FALLBACK_API_KEY") or config.get("AIHUB_IMAGE_API_KEY")
            missing = []
            if not fallback_base:
                missing.append("AIHUB_TEXT_FALLBACK_BASE_URL or AIHUB_IMAGE_BASE_URL")
            if not fallback_key:
                missing.append("AIHUB_TEXT_FALLBACK_API_KEY or AIHUB_IMAGE_API_KEY")
            if not config.get("AIHUB_TEXT_FALLBACK_MODEL", "").strip():
                missing.append("AIHUB_TEXT_FALLBACK_MODEL")
            if missing:
                issues.append({
                    "level": "error", "area": "text_fallback_api",
                    "message": f"Missing configuration: {', '.join(missing)}",
                })
        fallback_style = config.get("AIHUB_TEXT_FALLBACK_API_STYLE", "").strip().lower()
        if fallback_style and fallback_style not in {"chat_completions", "responses"}:
            issues.append({
                "level": "error", "area": "text_fallback_api",
                "message": "AIHUB_TEXT_FALLBACK_API_STYLE must be responses or chat_completions",
            })
    image_base, image_key = image_api_connection(config)
    if require_image:
        if not image_base or not image_key or not config.get("AIHUB_IMAGE_MODEL"):
            issues.append({"level": "error", "area": "image_api", "message": "Image API URL, key, and model are required"})
    if require_vision and unified_preparation_enabled(config):
        try:
            product_processing_connection(config)
        except ValueError as error:
            issues.append({"level": "error", "area": "product_processing", "message": str(error)})
    elif require_vision:
        if not image_base or not image_key:
            issues.append({
                "level": "error", "area": "vision_api",
                "message": "Vision description reuses the image API URL and key; both are required",
            })
        models = vision_description_models(config)
        if len(models) < 2:
            issues.append({
                "level": "error", "area": "vision_api",
                "message": "Vision description requires distinct primary and fallback models",
            })

    configured_oss_keys = [key for key in OSS_REQUIRED_KEYS if config.get(key, "").strip()]
    if configured_oss_keys and len(configured_oss_keys) != len(OSS_REQUIRED_KEYS):
        missing = [key for key in OSS_REQUIRED_KEYS if not config.get(key, "").strip()]
        issues.append({"level": "error", "area": "oss", "message": f"Partial OSS configuration; missing: {', '.join(missing)}"})
    elif require_oss and not oss_is_configured(config):
        issues.append({"level": "error", "area": "oss", "message": "OSS upload was requested but OSS configuration is incomplete"})
    elif oss_is_configured(config) and not config.get("OSS_PUBLIC_BASE_URL", "").strip():
        issues.append({"level": "warning", "area": "oss", "message": "OSS_PUBLIC_BASE_URL is not set; the default bucket URL will be checked for public access"})
    return issues
