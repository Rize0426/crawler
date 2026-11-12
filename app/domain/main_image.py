"""Shared backfill rules for editable main-image fields."""

from __future__ import annotations

import re
from typing import Any

from app.domain.contracts import FieldSource, ProductDraft, SourceField


def fill_main_image_fields(
    draft: ProductDraft, values: dict[str, Any], *,
    source: FieldSource, source_file: str,
) -> None:
    for name, key in (
        ("main_image_title", "product_name"),
        ("main_image_subtitle", "main_image_subtitle"),
        ("material", "material"),
    ):
        incoming = values.get(name, values.get(key))
        current = getattr(draft, name)
        if current.source == FieldSource.MANUAL or incoming in (None, "", []):
            continue
        if current.value in (None, "") or current.source == FieldSource.DEFAULT:
            setattr(draft, name, SourceField[str](
                value=str(incoming).strip(), source=source, source_file=source_file,
            ))


def fill_component_colors(draft: ProductDraft, colors: Any) -> None:
    if draft.component_colors_source == "manual":
        return
    if isinstance(colors, str):
        colors = re.split(r"[,，、;/；|]+", colors)
    if not isinstance(colors, list):
        return
    cleaned = list(dict.fromkeys(str(color).strip() for color in colors if str(color).strip()))
    if cleaned and (not draft.component_colors or draft.component_colors_source == "sku_spec_name"):
        draft.component_colors = cleaned
        draft.component_colors_source = "extracted"


def fill_import_sku_colors(draft: ProductDraft) -> ProductDraft:
    if not draft.component_colors and draft.component_colors_source != "manual":
        value = next((str(sku.spec_1.value).strip() for sku in draft.skus
                      if str(sku.sku_spec_name.value or "").strip() == "颜色"
                      and sku.spec_1.value and str(sku.spec_1.value).strip()), "")
        if value:
            draft.component_colors = list(dict.fromkeys(
                part.strip() for part in re.split(r"[,，、;/；|]+", value) if part.strip()
            ))
            # 沿用已存草稿的来源标记，后续显式组成色仍可覆盖自动回填。
            draft.component_colors_source = "sku_spec_name"
    return draft


def single_sku_color(draft: ProductDraft) -> bool:
    """Component palettes are not selectable SKU variants."""
    if len(draft.skus) != 1:
        return False
    sku = draft.skus[0]
    name = str(sku.sku_spec_name.value or "").strip().casefold()
    spec = str(sku.spec_1.value or "").strip().casefold()
    return name in {"color", "colour", "颜色", "颜色分类"} or spec.startswith(("color:", "colour:"))


def apply_primary_sku_color(draft: ProductDraft, color: str, template_key: str) -> None:
    if not color.strip() or not single_sku_color(draft):
        return
    target = draft.skus[0].spec_1
    if target.source == FieldSource.MANUAL or target.confirmed:
        return
    value = ("color:" if template_key == "amazon-us-v1" else "") + color.strip()
    draft.skus[0].spec_1 = target.model_copy(update={"value": value})


def normalize_primary_sku_color(draft: ProductDraft, template_key: str) -> None:
    """Repair an old automatic palette spec locally; manual fields remain authoritative."""
    if not single_sku_color(draft):
        return
    value = str(draft.skus[0].spec_1.value or "").strip()
    color = draft.component_colors[0] if draft.component_colors else ""
    if template_key in {"amazon-us-v1", "miaoshou-crossborder-v1"}:
        if re.search(r"[\u3400-\u9fff]", color) or not color:
            color = re.split(r"[,，、;/；|]+", value.split(":", 1)[-1])[0].strip()
        if re.search(r"[\u3400-\u9fff]", color):
            return
    apply_primary_sku_color(draft, color, template_key)
