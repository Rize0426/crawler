"""版本化图片槽位合同，供批次、单图任务和导出共同使用。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from app.domain.contracts import ImageTextLanguage
from app.generation.images import (
    PRODUCT_MAIN_OUTPUT_SIZE,
    PRODUCT_MAIN_PLAIN_SLOT,
    PRODUCT_MAIN_TEXT_SLOT,
    ZH_DETAIL_OUTPUT_SIZE,
    detail_image_generation_options,
    load_image_modules,
)
from app.paths import IMAGE_MODULES_CONFIG


@dataclass(frozen=True)
class ImageSlotSpec:
    slot: str
    kind: str
    order: int
    output_size: tuple[int, int]
    usage: str

    @property
    def label(self) -> str:
        return {
            "00_product_main_plain": "纯白商品主图",
            "00_product_main_text": "图文白底主图",
            "01_lifestyle_atmosphere": "场景氛围图",
            "02_detail_closeup": "细节特写图",
            "03_features_function": "卖点功能图",
            "04_dimensions_specs": "尺寸规格图",
        }.get(self.slot, self.slot)


@dataclass(frozen=True)
class ImageProfile:
    key: str
    version: str
    slots: tuple[ImageSlotSpec, ...]

    @property
    def expected_count(self) -> int:
        return len(self.slots)


def image_profile(
    template_key: str,
    language: ImageTextLanguage | str,
    *,
    modules: list[dict[str, Any]] | None = None,
) -> ImageProfile:
    """根据模板/语言确定槽位；未知模板不会静默回退。"""

    normalized = ImageTextLanguage(language)
    detail_modules = modules or load_image_modules(IMAGE_MODULES_CONFIG)
    if template_key == "miaoshou-crossborder-v1":
        from app.generation.crossborder import OUTPUT_SIZE as CROSSBORDER_SIZE

        if normalized != ImageTextLanguage.EN:
            raise ValueError("CROSSBORDER_IMAGE_LANGUAGE_MUST_BE_EN")
        return ImageProfile("en-six", "en-six-v2", (
            ImageSlotSpec(PRODUCT_MAIN_TEXT_SLOT, "generated_main", 1, CROSSBORDER_SIZE, "主图、详情图"),
            ImageSlotSpec(PRODUCT_MAIN_PLAIN_SLOT, "generated_main", 2, CROSSBORDER_SIZE, "主图、详情图"),
            *(ImageSlotSpec(str(module["slot"]), "detail", index + 3, CROSSBORDER_SIZE, str(module.get("brief") or "详情图"))
              for index, module in enumerate(detail_modules)),
        ))
    if template_key == "douyin-miaoshou-v1":
        if normalized != ImageTextLanguage.ZH_CN:
            raise ValueError("MIAOSHOU_IMAGE_LANGUAGE_MUST_BE_ZH_CN")
        detail_size = ZH_DETAIL_OUTPUT_SIZE
        slots = [
            ImageSlotSpec(PRODUCT_MAIN_TEXT_SLOT, "generated_main", 1, PRODUCT_MAIN_OUTPUT_SIZE, "主图位置1、详情首图"),
            ImageSlotSpec(PRODUCT_MAIN_PLAIN_SLOT, "generated_main", 2, PRODUCT_MAIN_OUTPUT_SIZE, "详情第2张"),
        ]
        slots.extend(
            ImageSlotSpec(str(module["slot"]), "detail", index + 3, detail_size, str(module.get("brief") or "详情图"))
            for index, module in enumerate(detail_modules)
        )
        return ImageProfile("zh-cn-six", "zh-cn-six-v2", tuple(slots))
    if template_key == "amazon-us-v1":
        detail_options = detail_image_generation_options("amazon", normalized)
        return ImageProfile(
            "amazon-detail-four", "amazon-detail-four-v1",
            tuple(
                ImageSlotSpec(str(module["slot"]), "detail", index + 1, tuple(detail_options["output_size"]), str(module.get("brief") or "详情图"))
                for index, module in enumerate(detail_modules)
            ),
        )
    raise ValueError(f"UNSUPPORTED_IMAGE_PROFILE: {template_key}/{normalized.value}")


def slot_order(profile: ImageProfile) -> dict[str, int]:
    return {item.slot: item.order for item in profile.slots}

