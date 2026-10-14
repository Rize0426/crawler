"""根据 resources 目录中的版本化配置解析项目输入路径。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from app.domain.contracts import ImageTextLanguage
from app.product_sources.contracts import ProductSourceKind

ROOT = Path(__file__).resolve().parent.parent
RESOURCE_DIR = ROOT / "resources"
PIPELINE_CONFIG = RESOURCE_DIR / "pipeline_config.json"


def load_pipeline_config(path: Path = PIPELINE_CONFIG) -> dict[str, Any]:
    """读取并基础校验不含密钥的流程配置。"""

    if not path.is_file():
        raise FileNotFoundError(f"Pipeline configuration is missing: {path}")
    value = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(value, dict) or not isinstance(value.get("inputs"), dict):
        raise ValueError(f"Pipeline configuration must contain an inputs object: {path}")
    return value


def resource_path(value: str) -> Path:
    """解析资源路径，并阻止配置越出 resources 目录。"""

    path = (RESOURCE_DIR / value).resolve()
    try:
        path.relative_to(RESOURCE_DIR.resolve())
    except ValueError as error:
        raise ValueError(f"Configured resource path leaves the resources directory: {value}") from error
    return path


SETTINGS = load_pipeline_config()
INPUTS = SETTINGS["inputs"]
INITIAL_SAMPLE_DIR = resource_path(str(Path(INPUTS["seed_listing"]).parent))
SEED_TXT = resource_path(INPUTS["seed_listing"])
ASSET_GUIDE = resource_path(INPUTS["asset_guide"])
_IMAGE_PROMPT_INPUTS = INPUTS.get("image_prompts")
if not isinstance(_IMAGE_PROMPT_INPUTS, dict):
    raise ValueError("Pipeline configuration must contain an inputs.image_prompts object")
IMAGE_PROMPTS_BY_SOURCE: dict[ProductSourceKind, dict[ImageTextLanguage, Path]] = {}
for source in ProductSourceKind:
    source_prompts = _IMAGE_PROMPT_INPUTS.get(source.value)
    if not isinstance(source_prompts, dict):
        raise ValueError(f"Pipeline configuration is missing image prompts for source: {source.value}")
    IMAGE_PROMPTS_BY_SOURCE[source] = {
        ImageTextLanguage(language): resource_path(str(path))
        for language, path in source_prompts.items()
    }

# 旧调用方仍按语言取得历史默认来源：英文为 Amazon，中文为淘宝。
IMAGE_PROMPTS = {
    ImageTextLanguage.EN: IMAGE_PROMPTS_BY_SOURCE[ProductSourceKind.AMAZON][ImageTextLanguage.EN],
    ImageTextLanguage.ZH_CN: IMAGE_PROMPTS_BY_SOURCE[ProductSourceKind.TAOBAO][ImageTextLanguage.ZH_CN],
}


def image_prompt_path(
    language: ImageTextLanguage | str,
    source: ProductSourceKind | str | None = None,
) -> Path:
    """按商品来源和图片文案语言返回模板，旧调用方可省略来源。"""

    normalized_language = ImageTextLanguage(language)
    normalized_source = (
        ProductSourceKind(source)
        if source is not None
        else (
            ProductSourceKind.AMAZON
            if normalized_language == ImageTextLanguage.EN
            else ProductSourceKind.TAOBAO
        )
    )
    try:
        return IMAGE_PROMPTS_BY_SOURCE[normalized_source][normalized_language]
    except KeyError as error:
        raise ValueError(
            f"Unsupported image prompt source/language combination: "
            f"{normalized_source.value}/{normalized_language.value}"
        ) from error


# 兼容尚未迁移的英文调用方；第二部分会把执行路径改为显式语言选择。
IMAGE_PROMPT = image_prompt_path(ImageTextLanguage.EN)
IMAGE_PROMPT_CHINESE = image_prompt_path(ImageTextLanguage.ZH_CN)
IMAGE_PROMPT_AMAZON_CHINESE = image_prompt_path(ImageTextLanguage.ZH_CN, ProductSourceKind.AMAZON)
IMAGE_PROMPT_TAOBAO = image_prompt_path(ImageTextLanguage.ZH_CN, ProductSourceKind.TAOBAO)
IMAGE_MODULES_CONFIG = resource_path(INPUTS["image_modules"])
SEED_IMAGE = resource_path(INPUTS["seed_image"])
REFERENCE_IMAGES_DIR = resource_path(INPUTS["reference_images_dir"])
REFERENCE_IMAGES = sorted(
    path
    for path in REFERENCE_IMAGES_DIR.iterdir()
    if path.is_file() and path.suffix.lower() in {".jpg", ".jpeg", ".png", ".webp"}
) if REFERENCE_IMAGES_DIR.is_dir() else []
IMPORT_TEMPLATE = resource_path(INPUTS["import_template"])
IMPORT_MAPPING = resource_path(INPUTS["import_mapping"])
PRODUCT_FACTS = resource_path(INPUTS["product_facts"])

# 妙手模板与旧 Amazon 模板共存；模板注册表显式选择，不改变历史默认值。
MIAOSHOU_DOUYIN_TEMPLATE = resource_path("miaoshou_douyin_v1.xlsx")
MIAOSHOU_DOUYIN_MAPPING = resource_path("miaoshou_douyin_v1.mapping.json")
