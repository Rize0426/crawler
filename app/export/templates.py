"""平台导入模板注册表。

模板决定发布字段、表单配置和导出策略，不决定采集来源。
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from app.domain.contracts import ImageTextLanguage
from app.paths import (
    IMPORT_MAPPING,
    IMPORT_TEMPLATE,
    MIAOSHOU_DOUYIN_MAPPING,
    MIAOSHOU_DOUYIN_TEMPLATE,
)
from app.paths import resource_path

CROSSBORDER_TEMPLATE_KEY = "miaoshou-crossborder-v1"


@dataclass(frozen=True)
class PlatformTemplate:
    key: str
    label: str
    platform: str
    marketplace: str
    language: str
    copy_language: ImageTextLanguage
    copy_adapter: str
    validation_profile: str
    rules_summary: str
    template_path: Path
    mapping_path: Path
    form_profile: str = "amazon-us-v1"
    image_profile: str = "amazon-detail-four-v2"
    export_profile: str = "amazon-us"
    required_image_language: ImageTextLanguage | None = None
    required_product_fields: tuple[str, ...] = (
        "spu", "listing.english_title", "category_id", "brand_id", "weight",
        "product_length", "product_width", "product_height",
    )
    title_label: str = "英文标题"
    title_min_length: int = 30
    title_max_length: int = 150
    title_language: str = "en"
    spec_format: str = "key:value"
    spec_required: bool = True
    max_spec_dimensions: int = 3


TEMPLATES = {
    CROSSBORDER_TEMPLATE_KEY: PlatformTemplate(
        key=CROSSBORDER_TEMPLATE_KEY, label="跨境电商 · 妙手英文模板",
        platform="miaoshou", marketplace="global", language="en",
        copy_language=ImageTextLanguage.EN, copy_adapter=CROSSBORDER_TEMPLATE_KEY,
        validation_profile=CROSSBORDER_TEMPLATE_KEY,
        rules_summary="英文商品文案；22 列；六张 1024×1024 图片，每张不超过 2 MB；USD/CNY 国外定价",
        template_path=resource_path("miaoshou_crossborder_v1.xlsx"),
        mapping_path=resource_path("miaoshou_crossborder_v1.mapping.json"),
        form_profile="miaoshou-v1", image_profile="en-six-v4",
        export_profile=CROSSBORDER_TEMPLATE_KEY, required_image_language=ImageTextLanguage.EN,
        required_product_fields=("spu", "title"), title_label="英文商品标题",
        title_min_length=1, title_language="en", spec_format="value", spec_required=False,
        max_spec_dimensions=2,
    ),
    "amazon-us-v1": PlatformTemplate(
        key="amazon-us-v1", label="Amazon 美国站表单",
        platform="amazon", marketplace="us", language="en-US",
        copy_language=ImageTextLanguage.EN,
        copy_adapter="amazon-us",
        validation_profile="amazon-us",
        rules_summary="英文 Listing；标题 30-150 字符；Amazon 美国站字段与导出限制",
        template_path=IMPORT_TEMPLATE, mapping_path=IMPORT_MAPPING,
        image_profile="amazon-detail-four-v2", export_profile="amazon-us",
    ),
    "douyin-miaoshou-v1": PlatformTemplate(
        key="douyin-miaoshou-v1", label="妙手模板（支持抖音抖店、小红书千帆）",
        platform="douyin", marketplace="cn", language="zh-CN",
        copy_language=ImageTextLanguage.ZH_CN,
        copy_adapter="douyin-miaoshou-v1",
        validation_profile="douyin-miaoshou-v1",
        rules_summary="支持抖音抖店 XLSX 与小红书千帆 ZIP；17 列；六张生成图；主图位置1与详情首图复用模板图文主图",
        template_path=MIAOSHOU_DOUYIN_TEMPLATE, mapping_path=MIAOSHOU_DOUYIN_MAPPING,
        form_profile="miaoshou-v1", image_profile="zh-cn-six-v3",
        export_profile="miaoshou-v1", required_image_language=ImageTextLanguage.ZH_CN,
        required_product_fields=("spu", "title"), title_label="中文商品标题",
        title_min_length=1, title_language="zh-CN", spec_format="value", spec_required=False,
    ),
}


def get_platform_template(key: str) -> PlatformTemplate:
    """只返回已登记模板，禁止未知平台静默回退到默认列映射。"""

    try:
        return TEMPLATES[key]
    except KeyError as error:
        raise ValueError(f"UNSUPPORTED_PLATFORM_TEMPLATE: {key}") from error


def template_image_language(key: str, language: ImageTextLanguage | str | None = None) -> ImageTextLanguage:
    template = get_platform_template(key)
    normalized = ImageTextLanguage(language) if language is not None else template.copy_language
    if template.required_image_language and normalized != template.required_image_language:
        raise ValueError(f"模板 {template.label} 的图片文案必须为 {template.required_image_language.value}")
    return normalized
