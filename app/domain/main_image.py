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
        name = next((str(sku.sku_spec_name.value).strip() for sku in draft.skus
                     if sku.sku_spec_name.value and str(sku.sku_spec_name.value).strip()), "")
        if name:
            draft.component_colors = list(dict.fromkeys(
                part.strip() for part in re.split(r"[,，、;/；|]+", name) if part.strip()
            ))
            draft.component_colors_source = "sku_spec_name"
    return draft
