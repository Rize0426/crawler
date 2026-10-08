"""批次 Excel 与校验报告导出。

完整草稿保留所有 SKU 行；可导入文件只包含无阻塞项且图片公网 HTTPS 已验证的
商品。模板指纹不一致时立即停止，避免模板升级后静默错列。
"""

from __future__ import annotations

import hashlib
import json
import re
import shutil
from copy import copy
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any

from openpyxl import load_workbook

from app.domain.contracts import IssueLevel, ProductDraft, ValidationIssue


@dataclass(frozen=True)
class VerifiedAssetUrls:
    """仅接受已由 OSS 存在性和匿名访问检查确认的公网地址。"""

    main: str = ""
    sku_by_id: dict[str, str] = field(default_factory=dict)
    spec_images_by_sku: dict[str, dict[int, str]] = field(default_factory=dict)
    spec_requested_by_sku: dict[str, set[int]] = field(default_factory=dict)
    carousel: tuple[str, ...] = ()
    details: tuple[str, ...] = ()
    verified: bool = False
    # 旧 worker 构造参数暂时保留；新导出不会用全局图片回填任一 SKU 槽位。
    sku: str = ""
    spec_2_image: str = ""
    spec_2_requested: bool = False


def _field_value(field: Any) -> Any:
    return field.value if field is not None else None


def _has_nonblank_value(value: Any) -> bool:
    """把仅含空白字符的规格值视为空。"""

    return value is not None and bool(str(value).strip())


def _millimeters_to_centimeters(value: Any) -> str:
    """使用十进制定点换算，避免 Excel 中出现二进制浮点噪声。"""

    if value in (None, ""):
        return ""
    converted = Decimal(str(value)) / Decimal("10")
    return format(converted.normalize(), "f")


def _form_number(value: Any, *, integer: bool = False) -> int | float | None:
    """只把无单位的纯数字表单值转换为模板可接受的数值。"""

    if isinstance(value, bool) or value in (None, ""):
        return None
    text = str(value).strip().replace(",", "")
    pattern = r"^[+-]?\d+$" if integer else r"^[+-]?(?:\d+\.?\d*|\.\d+)$"
    if not re.fullmatch(pattern, text):
        return None
    try:
        return int(text) if integer else float(text)
    except ValueError:
        return None


def _copy_style(sheet, source_row: int, target_row: int, max_column: int) -> None:
    if source_row == target_row:
        return
    sheet.row_dimensions[target_row].height = sheet.row_dimensions[source_row].height
    for column in range(1, max_column + 1):
        source = sheet.cell(source_row, column)
        target = sheet.cell(target_row, column)
        if source.has_style:
            target._style = copy(source._style)
        target.number_format = source.number_format
        target.alignment = copy(source.alignment)


def _validate_https(urls: list[str]) -> bool:
    return bool(urls) and all(value.startswith("https://") for value in urls)


def product_rows(
    product: ProductDraft,
    assets: VerifiedAssetUrls,
    *,
    first_excel_row: int,
) -> tuple[list[dict[str, Any]], list[ValidationIssue]]:
    """将一个商品展开成 SKU 行，并返回可定位到 Excel 行的阻塞项。"""

    # form_data 是视觉解析的通用字段；已映射到 ListingDraft 的值优先，空字段才使用它兜底。
    form_data = product.form_data if isinstance(product.form_data, dict) else {}
    bullet_values = [str(_field_value(item) or "") for item in product.listing.bullet_points]
    form_bullets = form_data.get("selling_points")
    if not any(bullet_values) and isinstance(form_bullets, list):
        bullet_values = [str(item).strip() for item in form_bullets[:5] if str(item).strip()]
    bullets = "\n".join(bullet_values)
    description_value = _field_value(product.listing.description) or form_data.get("description") or ""
    extra_facts = []
    for label, key in (("材质", "material"), ("规格", "specifications")):
        value = form_data.get(key)
        if value not in (None, "", []):
            extra_facts.append(f"{label}: {value}")
    description = "\n\n".join(part for part in (bullets, description_value, "\n".join(extra_facts)) if part).strip()
    carousel = list(assets.carousel)
    details = list(assets.details)
    rows: list[dict[str, Any]] = []
    issues: list[ValidationIssue] = []
    for offset, sku in enumerate(product.skus):
        excel_row = first_excel_row + offset
        sku_id = str(sku.id)
        sku_image = assets.sku_by_id.get(sku_id, "") if sku.upload_sku_image else ""
        spec_images = assets.spec_images_by_sku.get(sku_id, {})
        requested_specs = assets.spec_requested_by_sku.get(sku_id, set())
        spec_values = {
            1: _field_value(sku.spec_1),
            2: _field_value(sku.spec_2),
            3: _field_value(sku.spec_3),
        }
        written_spec_images = {
            index: (spec_images.get(index, "") if _has_nonblank_value(value) else "")
            for index, value in spec_values.items()
        }
        sku_value = _field_value(sku.sku) or form_data.get("sku") or ""
        price_value = _field_value(sku.price)
        if price_value in (None, ""):
            price_value = _form_number(form_data.get("price"))
        inventory_value = _field_value(sku.stock)
        if inventory_value in (None, ""):
            inventory_value = _form_number(form_data.get("inventory"), integer=True)
        values = {
            "spu": _field_value(product.spu),
            "title": str(
                _field_value(product.listing.english_title)
                or _field_value(product.title)
                or form_data.get("product_name")
                or ""
            )[:150],
            "category_id": _field_value(product.category_id),
            "main_image": assets.main,
            "weight_kg": _field_value(product.weight),
            "package_dimensions_cm": "x".join(str(value or "") for value in (
                _millimeters_to_centimeters(_field_value(product.package_length)),
                _millimeters_to_centimeters(_field_value(product.package_width)),
                _millimeters_to_centimeters(_field_value(product.package_height)),
            )),
            "spec_1": spec_values[1],
            "spec_1_image": written_spec_images[1],
            "spec_2": spec_values[2],
            "spec_2_image": written_spec_images[2],
            "spec_3": spec_values[3],
            "spec_3_image": written_spec_images[3],
            "sku": sku_value,
            "sku_image": sku_image,
            "price": price_value,
            "inventory": inventory_value,
            "carousel_images": ",".join(carousel),
            "detail_images": ",".join(details),
            "description": description,
            "brand_id": _field_value(product.brand_id),
            "size_template_id": _field_value(product.size_template_id),
            "dangerous_goods_code": (
                1 if _field_value(product.dangerous_goods_code) in (None, "")
                else _field_value(product.dangerous_goods_code)
            ),
        }
        required = {
            "spu", "title", "category_id", "main_image", "weight_kg", "package_dimensions_cm",
            "sku", "price", "inventory", "carousel_images", "detail_images",
            "brand_id", "dangerous_goods_code",
        }
        for field in required:
            if values[field] in (None, ""):
                issues.append(ValidationIssue(
                    level=IssueLevel.ERROR, code="EXPORT_REQUIRED_FIELD",
                    message=f"导出必填字段为空: {field}", product_id=product.id,
                    spu=_field_value(product.spu), sku=_field_value(sku.sku), field=field, excel_row=excel_row,
                ))
        if sku.upload_sku_image and not sku_image:
            issues.append(ValidationIssue(
                level=IssueLevel.ERROR, code="SKU_IMAGE_UPLOAD_FAILED",
                message="已选择上传 SKU 图片，但未获得通过公网验证的 HTTPS 地址",
                product_id=product.id, spu=_field_value(product.spu), sku=_field_value(sku.sku),
                field="sku_image", excel_row=excel_row,
            ))
        for spec_index, spec_value in spec_values.items():
            if (
                not _has_nonblank_value(spec_value)
                or spec_index not in requested_specs
                or written_spec_images[spec_index]
            ):
                continue
            issues.append(ValidationIssue(
                level=IssueLevel.ERROR, code=f"SPEC_{spec_index}_IMAGE_UPLOAD_FAILED",
                message=f"已选择规格{spec_index}图片，但未获得通过公网验证的 HTTPS 地址",
                product_id=product.id, spu=_field_value(product.spu), sku=_field_value(sku.sku),
                field=f"spec_{spec_index}_image", excel_row=excel_row,
            ))
        image_urls = [
            assets.main, *carousel, *details,
            *([sku_image] if sku_image else []),
            *(value for value in written_spec_images.values() if value),
        ]
        if not assets.verified or not _validate_https(image_urls):
            issues.append(ValidationIssue(
                level=IssueLevel.ERROR, code="ASSET_HTTPS_NOT_VERIFIED",
                message="图片必须是已验证匿名可访问的 HTTPS 地址", product_id=product.id,
                spu=_field_value(product.spu), sku=_field_value(sku.sku), field="images", excel_row=excel_row,
            ))
        rows.append(values)
    return rows, issues


def _write_rows(template: Path, mapping: dict[str, Any], destination: Path, rows: list[dict[str, Any]]) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(template, destination)
    workbook = load_workbook(destination)
    sheet = workbook[str(mapping.get("sheet", "0"))]
    start_row = int(mapping.get("data_start_row", 3))
    columns = {key: int(value) for key, value in mapping["columns"].items()}
    max_column = max(columns.values())
    for row in sheet.iter_rows(min_row=start_row, max_row=max(sheet.max_row, start_row), min_col=1, max_col=max_column):
        for cell in row:
            cell.value = None
    for offset, values in enumerate(rows):
        row_number = start_row + offset
        _copy_style(sheet, start_row, row_number, max_column)
        for field, column in columns.items():
            sheet.cell(row_number, column, values.get(field, ""))
    workbook.save(destination)
    workbook.close()


def export_batch(
    batch_id: str,
    products: list[ProductDraft],
    assets_by_product: dict[str, VerifiedAssetUrls],
    output_dir: Path,
    template: Path,
    mapping_path: Path,
) -> dict[str, Any]:
    """生成两个 Excel 和一个 JSON 校验报告，并返回前端汇总口径。"""

    mapping = json.loads(mapping_path.read_text(encoding="utf-8-sig"))
    actual_hash = hashlib.sha256(template.read_bytes()).hexdigest()
    if mapping.get("template_sha256") != actual_hash:
        raise ValueError("IMPORT_TEMPLATE_VERSION_MISMATCH")
    start_row = int(mapping.get("data_start_row", 3))
    all_rows: list[dict[str, Any]] = []
    ready_rows: list[dict[str, Any]] = []
    issues: list[ValidationIssue] = []
    ready_product_ids: set[str] = set()
    for product in products:
        rows, product_issues = product_rows(
            product, assets_by_product.get(str(product.id), VerifiedAssetUrls()),
            first_excel_row=start_row + len(all_rows),
        )
        all_rows.extend(rows)
        issues.extend(product_issues)
        if not any(item.level == IssueLevel.ERROR for item in product_issues):
            ready_rows.extend(rows)
            ready_product_ids.add(str(product.id))

    full_path = output_dir / "批量导入结果.xlsx"
    ready_path = output_dir / "批量导入_仅通过校验.xlsx"
    report_path = output_dir / f"批次校验报告_{batch_id}.json"
    _write_rows(template, mapping, full_path, all_rows)
    _write_rows(template, mapping, ready_path, ready_rows)
    report = {
        "batch_id": batch_id,
        "mapping_version": mapping.get("version"),
        "template_sha256": actual_hash,
        "product_count": len(products),
        "sku_count": len(all_rows),
        "import_ready_product_count": len(ready_product_ids),
        "import_ready_row_count": len(ready_rows),
        "blocked_row_count": len(all_rows) - len(ready_rows),
        "issues": [item.model_dump(mode="json") for item in issues],
        "artifacts": {"full": str(full_path), "ready": str(ready_path), "report": str(report_path)},
    }
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return report
