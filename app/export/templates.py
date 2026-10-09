"""平台导入模板注册表。

当前只开放 Amazon 美国站发布表单。模板只决定导出字段和发布平台，不决定采集来源或生成语言。
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from app.domain.contracts import ImageTextLanguage
from app.paths import IMPORT_MAPPING, IMPORT_TEMPLATE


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


TEMPLATES = {
    "amazon-us-v1": PlatformTemplate(
        key="amazon-us-v1", label="Amazon 美国站表单",
        platform="amazon", marketplace="us", language="en-US",
        copy_language=ImageTextLanguage.EN,
        copy_adapter="amazon-us",
        validation_profile="amazon-us",
        rules_summary="英文 Listing；标题 30-150 字符；Amazon 美国站字段与导出限制",
        template_path=IMPORT_TEMPLATE, mapping_path=IMPORT_MAPPING,
    ),
}


def get_platform_template(key: str) -> PlatformTemplate:
    """只返回已登记模板，禁止未知平台静默回退到默认列映射。"""

    try:
        return TEMPLATES[key]
    except KeyError as error:
        raise ValueError(f"UNSUPPORTED_PLATFORM_TEMPLATE: {key}") from error
