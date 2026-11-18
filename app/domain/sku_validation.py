"""SKU rules shared by form validation and the final export projection."""

from __future__ import annotations

import math
import re
from typing import Any

from app.domain.contracts import IssueLevel, ProductDraft, ValidationIssue


def sku_numeric_issues(
    product: ProductDraft, index: int, *, price: Any, stock: Any, max_stock: int | None = None,
) -> list[ValidationIssue]:
    """Validate populated numbers, leaving required-field rules to each template."""

    issues = []
    sku = product.skus[index]
    for field, value in (("price", price), ("stock", stock)):
        if value in (None, ""):
            continue
        try:
            number = float(value)
            valid = not isinstance(value, bool) and math.isfinite(number) and number >= 0
            if field == "stock":
                valid = valid and number.is_integer() and (max_stock is None or number <= max_stock)
        except (TypeError, ValueError, OverflowError):
            valid = False
        if valid:
            continue
        label = "价格必须为有限非负数" if field == "price" else (
            f"库存须为 0-{max_stock} 的整数" if max_stock is not None else "库存必须为有限非负整数"
        )
        issues.append(ValidationIssue(
            level=IssueLevel.ERROR, code="PRICE_FORMAT" if field == "price" else "STOCK_FORMAT",
            message=f"第 {index + 1} 个 SKU {label}", product_id=product.id,
            spu=str(product.spu.value or ""), sku=str(sku.sku.value or ""), field=f"skus.{index}.{field}",
        ))
    return issues


def specification_combination_issues(
    product: ProductDraft, *, spec_format: str, max_dimensions: int = 3,
) -> list[ValidationIssue]:
    """Compare nonempty combinations using the values the template will export."""

    owners: dict[tuple[str, ...], list[int]] = {}
    for index, sku in enumerate(product.skus):
        parts = []
        for dimension in range(1, max_dimensions + 1):
            raw = str(getattr(sku, f"spec_{dimension}").value or "").strip()
            if spec_format == "value":
                raw = re.split(r"[:：]", raw, maxsplit=1)[-1].strip()
            else:
                raw = ":".join(part.strip() for part in raw.split(":"))
            parts.append(" ".join(raw.split()).casefold())
        # Blank single-spec drafts have no explicit combination to compare.
        if any(parts):
            owners.setdefault(tuple(parts), []).append(index)
    issues = []
    for indices in owners.values():
        if len(indices) < 2:
            continue
        rows = "、".join(str(index + 1) for index in indices)
        for index in indices:
            issues.append(ValidationIssue(
                level=IssueLevel.ERROR, code="DUPLICATE_SKU_COMBINATION",
                message=f"第 {rows} 个 SKU 的规格组合重复，请合并或修改规格",
                product_id=product.id, spu=str(product.spu.value or ""),
                sku=str(product.skus[index].sku.value or ""), field=f"skus.{index}.spec_1",
            ))
    return issues
