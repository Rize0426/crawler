"""平台导入模板注册表。

当前只开放 Amazon 美国站，新增地区时在此注册独立模板和映射，不修改 worker。
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from app.paths import IMPORT_MAPPING, IMPORT_TEMPLATE


@dataclass(frozen=True)
class PlatformTemplate:
    key: str
    label: str
    platform: str
    marketplace: str
    language: str
    template_path: Path
    mapping_path: Path


TEMPLATES = {
    "amazon-us-v1": PlatformTemplate(
        key="amazon-us-v1", label="Amazon 美国站 · 当前模板",
        platform="amazon", marketplace="us", language="en-US",
        template_path=IMPORT_TEMPLATE, mapping_path=IMPORT_MAPPING,
    ),
}


def get_platform_template(key: str) -> PlatformTemplate:
    """只返回已登记模板，禁止未知平台静默回退到默认列映射。"""

    try:
        return TEMPLATES[key]
    except KeyError as error:
        raise ValueError(f"UNSUPPORTED_PLATFORM_TEMPLATE: {key}") from error
