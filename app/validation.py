"""在启动爬虫或付费 API 请求前执行本地预检。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from openpyxl import load_workbook
from PIL import Image

from app.config import validate_service_config
from app.generation.images import PROMPT_PLACEHOLDERS, load_image_modules
from app.paths import (
    ASSET_GUIDE,
    IMAGE_MODULES_CONFIG,
    IMAGE_PROMPTS_BY_SOURCE,
    IMPORT_MAPPING,
    IMPORT_TEMPLATE,
    PRODUCT_FACTS,
    REFERENCE_IMAGES,
    SEED_IMAGE,
    SEED_TXT,
)

def validate_startup(
    config: dict[str, str],
    *,
    require_text: bool,
    require_image: bool,
    require_oss: bool,
) -> list[dict[str, Any]]:
    """校验服务配置、资源文件、图片、商品事实和模板映射。"""

    issues = validate_service_config(
        config, require_text=require_text, require_image=require_image, require_oss=require_oss
    )
    required_files = {
        "seed_listing": SEED_TXT,
        "asset_guide": ASSET_GUIDE,
        "image_modules": IMAGE_MODULES_CONFIG,
        "seed_image": SEED_IMAGE,
        "import_template": IMPORT_TEMPLATE,
        "import_mapping": IMPORT_MAPPING,
        "product_facts": PRODUCT_FACTS,
    }
    image_prompts = {
        (source, language): path
        for source, prompts in IMAGE_PROMPTS_BY_SOURCE.items()
        for language, path in prompts.items()
    }
    required_files.update({
        f"image_prompt:{source.value}:{language.value}": path
        for (source, language), path in image_prompts.items()
    })
    for name, path in required_files.items():
        if not path.is_file():
            issues.append({"level": "error", "area": name, "message": f"Required file is missing: {path}"})
    if not REFERENCE_IMAGES:
        issues.append({"level": "error", "area": "reference_images", "message": "No reference images were found"})
    for path in [SEED_IMAGE, *REFERENCE_IMAGES]:
        if not path.is_file():
            continue
        try:
            with Image.open(path) as image:
                image.verify()
        except Exception as error:
            issues.append({"level": "error", "area": "images", "message": f"Invalid image {path.name}: {error}"})
    for (source, language), prompt_path in image_prompts.items():
        if not prompt_path.is_file():
            continue
        template = prompt_path.read_text(encoding="utf-8-sig")
        missing = [placeholder for placeholder in PROMPT_PLACEHOLDERS if placeholder not in template]
        if missing:
            issues.append({
                "level": "error",
                "area": f"image_prompt:{source.value}:{language.value}",
                "message": (
                    f"Image prompt template for {source.value}/{language.value} is missing placeholders: "
                    f"{', '.join(missing)}"
                ),
            })
    if IMAGE_MODULES_CONFIG.is_file():
        try:
            load_image_modules(IMAGE_MODULES_CONFIG)
        except Exception as error:
            issues.append({"level": "error", "area": "image_modules", "message": str(error)})
    if IMPORT_MAPPING.is_file() and IMPORT_TEMPLATE.is_file():
        try:
            mapping = json.loads(IMPORT_MAPPING.read_text(encoding="utf-8-sig"))
            sheet_name = str(mapping.get("sheet") or "0")
            workbook = load_workbook(IMPORT_TEMPLATE, read_only=True, data_only=False)
            if sheet_name not in workbook.sheetnames:
                issues.append({"level": "error", "area": "import_template", "message": f"Worksheet {sheet_name} is missing"})
            elif max(int(value) for value in mapping["columns"].values()) > workbook[sheet_name].max_column:
                issues.append({"level": "error", "area": "import_mapping", "message": "Mapping references a column outside the template"})
            workbook.close()
        except Exception as error:
            issues.append({"level": "error", "area": "import_mapping", "message": f"Template or mapping validation failed: {error}"})
    if PRODUCT_FACTS.is_file():
        try:
            facts = json.loads(PRODUCT_FACTS.read_text(encoding="utf-8-sig"))
            if not facts.get("skus"):
                issues.append({"level": "warning", "area": "product_facts", "message": "No SKU facts are configured; export will remain a non-importable draft"})
        except Exception as error:
            issues.append({"level": "error", "area": "product_facts", "message": f"Invalid product facts JSON: {error}"})
    return issues


def raise_for_startup_errors(issues: list[dict[str, Any]]) -> None:
    """遇到错误时停止运行，同时允许明确的非阻塞警告继续。"""

    errors = [item for item in issues if item.get("level") == "error"]
    if errors:
        summary = "; ".join(str(item.get("message") or "validation error") for item in errors)
        raise RuntimeError(f"Startup validation failed: {summary}")
