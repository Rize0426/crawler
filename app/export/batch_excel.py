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

from app.domain.contracts import FieldSource, IssueLevel, ProductDraft, ValidationIssue
from app.domain.sku_validation import sku_numeric_issues, specification_combination_issues
from app.io_utils import atomic_output_path, save_json


@dataclass(frozen=True)
class VerifiedAssetUrls:
    """仅接受已由 OSS 存在性和匿名访问检查确认的公网地址。"""

    main: str = ""
    sku_by_id: dict[str, str] = field(default_factory=dict)
    spec_images_by_sku: dict[str, dict[int, str]] = field(default_factory=dict)
    spec_requested_by_sku: dict[str, set[int]] = field(default_factory=dict)
    carousel: tuple[str, ...] = ()
    details: tuple[str, ...] = ()
    generated_by_slot: dict[str, str] = field(default_factory=dict)
    generated_paths_by_slot: dict[str, str] = field(default_factory=dict)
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


def _sku_image_issues(
    product: ProductDraft, assets: VerifiedAssetUrls, index: int, url: str, excel_row: int,
) -> list[ValidationIssue]:
    if not product.skus[index].upload_sku_image or (assets.verified and _validate_https([url])):
        return []
    return [ValidationIssue(
        level=IssueLevel.ERROR, code="SKU_IMAGE_UPLOAD_FAILED",
        message="已选择上传 SKU 图片，但未获得通过公网验证的 HTTPS 地址",
        product_id=product.id, spu=product.spu.value, sku=product.skus[index].sku.value,
        field="sku_image", excel_row=excel_row,
    )]


def product_rows(
    product: ProductDraft,
    assets: VerifiedAssetUrls,
    *,
    first_excel_row: int,
) -> tuple[list[dict[str, Any]], list[ValidationIssue]]:
    """将一个商品展开成 SKU 行，并返回可定位到 Excel 行的阻塞项。"""

    product.refresh_processing_price()
    # form_data 是视觉解析的通用字段；已映射到 ListingDraft 的值优先，空字段才使用它兜底。
    form_data = product.form_data if isinstance(product.form_data, dict) else {}
    bullet_values = [str(_field_value(item) or "") for item in product.listing.bullet_points]
    form_bullets = form_data.get("selling_points")
    if (
        not any(bullet_values) and isinstance(form_bullets, list)
        and not any(item.source == FieldSource.MANUAL or item.confirmed for item in product.listing.bullet_points)
    ):
        bullet_values = [str(item).strip() for item in form_bullets[:5] if str(item).strip()]
    bullets = "\n".join(bullet_values)
    description_field = product.listing.description
    description_value = _field_value(description_field) or ""
    if not description_value and description_field.source != FieldSource.MANUAL and not description_field.confirmed:
        description_value = form_data.get("description") or ""
    extra_facts = []
    for label, key in (("材质", "material"), ("规格", "specifications")):
        value = form_data.get(key)
        if value not in (None, "", []):
            extra_facts.append(f"{label}: {value}")
    description = "\n\n".join(part for part in (bullets, description_value, "\n".join(extra_facts)) if part).strip()
    carousel = list(assets.carousel)
    details = list(assets.details)
    rows: list[dict[str, Any]] = []
    issues = specification_combination_issues(product, spec_format="key:value")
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
        numeric_issues = sku_numeric_issues(
            product, offset, price=price_value, stock=inventory_value, max_stock=99999,
        )
        for issue in numeric_issues:
            issue.excel_row = excel_row
        issues.extend(numeric_issues)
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
            "product_dimensions_cm": "x".join(str(value or "") for value in (
                _millimeters_to_centimeters(_field_value(product.product_length)),
                _millimeters_to_centimeters(_field_value(product.product_width)),
                _millimeters_to_centimeters(_field_value(product.product_height)),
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
            "spu", "title", "category_id", "main_image", "weight_kg", "product_dimensions_cm",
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
        issues.extend(_sku_image_issues(product, assets, offset, sku_image, excel_row))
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


def _miaoshou_spec_value(field: Any) -> str:
    value = str(_field_value(field) or "").strip()
    if ":" in value or "：" in value:
        value = re.split(r"[:：]", value, maxsplit=1)[1].strip()
    return value


def _miaoshou_sku_spec_name(sku: Any) -> str:
    explicit = _miaoshou_spec_value(getattr(sku, "sku_spec_name", None))
    if explicit:
        return explicit
    return "颜色" if _miaoshou_spec_value(sku.spec_1) else ""


def miaoshou_title(product: ProductDraft) -> str:
    """妙手只使用确认表单中的中文标题，不依赖 Listing 文案生成。"""

    form_data = product.form_data if isinstance(product.form_data, dict) else {}
    confirmed = str(_field_value(product.title) or "").strip() if product.title.confirmed else ""
    return str(
        confirmed
        or form_data.get("title_zh")
        or _field_value(product.title)
        or ""
    ).strip()


def miaoshou_product_rows(
    product: ProductDraft,
    assets: VerifiedAssetUrls,
    *,
    first_excel_row: int,
) -> tuple[list[dict[str, Any]], list[ValidationIssue]]:
    """构造抖音妙手 17 列行；所有图片只来自当前生成槽位。"""

    product.refresh_processing_price()
    form_data = product.form_data if isinstance(product.form_data, dict) else {}
    title = miaoshou_title(product)
    attributes = (
        form_data.get("attributes")
        if "attributes" in form_data
        else form_data.get("selling_points") or form_data.get("material") or ""
    )
    if isinstance(attributes, list):
        attributes = "；".join(str(value).strip() for value in attributes if str(value).strip())
    text_main = assets.generated_by_slot.get("00_product_main_text", "")
    detail_slots = tuple(
        assets.generated_by_slot.get(slot, "")
        for slot in (
            "00_product_main_text", "00_product_main_plain",
            "01_lifestyle_atmosphere", "02_detail_closeup",
            "03_features_function", "04_dimensions_specs",
        )
    )
    detail_urls = tuple(value for value in detail_slots if value)
    rows: list[dict[str, Any]] = []
    issues = specification_combination_issues(product, spec_format="value")
    for offset, sku in enumerate(product.skus):
        row = first_excel_row + offset
        sku_value = _field_value(sku.sku)
        price = _field_value(sku.price)
        stock = _field_value(sku.stock)
        sku_spec_name = _miaoshou_sku_spec_name(sku)
        spec_1 = _miaoshou_spec_value(sku.spec_1)
        numeric_issues = sku_numeric_issues(product, offset, price=price, stock=stock)
        for issue in numeric_issues:
            issue.excel_row = row
        issues.extend(numeric_issues)
        values = {
            "spu": _field_value(product.spu), "title": title,
            "sku_spec_name": sku_spec_name,
            "spec_1": spec_1,
            "spec_2": _miaoshou_spec_value(sku.spec_2),
            "spec_3": _miaoshou_spec_value(sku.spec_3),
            "sku": sku_value, "price": price, "inventory": stock,
            "sku_image": assets.sku_by_id.get(str(sku.id), "") if sku.upload_sku_image else "",
            "main_image_1": text_main, "main_image_2": "", "main_image_3": "", "main_image_4": "", "main_image_5": "",
            "detail_images": ",".join(detail_urls), "attributes": str(attributes),
        }
        issues.extend(_sku_image_issues(product, assets, offset, values["sku_image"], row))
        for field in ("spu", "title", "sku", "price", "inventory", "main_image_1", "detail_images"):
            if values[field] in (None, ""):
                issues.append(ValidationIssue(
                    level=IssueLevel.ERROR, code="EXPORT_REQUIRED_FIELD",
                    message=f"妙手导出必填字段为空: {field}", product_id=product.id,
                    spu=_field_value(product.spu), sku=str(sku_value or ""), field=field, excel_row=row,
                ))
        urls = list(detail_urls)
        if not assets.verified or not text_main.startswith("https://") or len(urls) != 6 or not all(url.startswith("https://") for url in urls):
            issues.append(ValidationIssue(
                level=IssueLevel.ERROR, code="MIAOSHOU_IMAGES_NOT_READY",
                message="妙手模板要求六个生成槽位均为已验证 HTTPS 地址",
                product_id=product.id, spu=_field_value(product.spu), sku=str(sku_value or ""),
                field="detail_images", excel_row=row,
            ))
        rows.append(values)
    return rows, issues


def crossborder_product_rows(
    product: ProductDraft, assets: VerifiedAssetUrls, *, first_excel_row: int,
) -> tuple[list[dict[str, Any]], list[ValidationIssue]]:
    from app.export.crossborder import KEY, publication_description, publication_issues
    from app.generation.crossborder import SLOTS, image_problem

    product.form_data["publication_template"] = KEY
    product.refresh_processing_price()
    pricing = product.form_data.get("pricing") or {}
    urls = [assets.generated_by_slot.get(slot, "") for slot in SLOTS]
    image_text = ",".join(url for url in urls if url)
    issues = publication_issues(product) + specification_combination_issues(
        product, spec_format="value", max_dimensions=2,
    )
    for slot in SLOTS:
        problem = image_problem(assets.generated_paths_by_slot.get(slot))
        if problem:
            issues.append(ValidationIssue(
                level=IssueLevel.ERROR, code="CROSSBORDER_IMAGE_INVALID",
                message=f"{slot}：{problem}", product_id=product.id, field=f"assets.{slot}",
            ))
    if not assets.verified or len([url for url in urls if url.startswith("https://")]) != 6:
        issues.append(ValidationIssue(
            level=IssueLevel.ERROR, code="CROSSBORDER_IMAGES_NOT_READY",
            message="跨境模板要求六张已验证的 HTTPS 图片", product_id=product.id, field="images",
        ))
    rows = []
    for index, sku in enumerate(product.skus):
        excel_row = first_excel_row + index
        sku_image = assets.sku_by_id.get(str(sku.id), "") if sku.upload_sku_image else ""
        issues.extend(_sku_image_issues(product, assets, index, sku_image, excel_row))
        numeric_issues = sku_numeric_issues(product, index, price=sku.price.value, stock=sku.stock.value)
        for issue in numeric_issues:
            issue.excel_row = excel_row
        issues.extend(numeric_issues)
        values = {
            "spu": product.spu.value, "title": product.title.value,
            "currency": pricing.get("currency") or (product.form_data.get("pricing_settings") or {}).get("currency", "CNY"),
            "main_images": image_text,
            "source_link": "", "source_platform": "", "source_id": "",
            "description": publication_description(product),
            "detail_images": image_text, "source_category": product.form_data.get("source_category") or "",
            "custom_attributes": "", "product_video": "", "product_certificate": "", "size_chart": "",
            "spec_1": _miaoshou_spec_value(sku.spec_1), "spec_2": _miaoshou_spec_value(sku.spec_2),
            "sku": sku.sku.value, "price": sku.price.value,
            "sku_image": sku_image, "inventory": sku.stock.value,
            "weight_kg": product.weight.value,
            "dimensions_cm": "X".join(_millimeters_to_centimeters(value) for value in (
                product.product_length.value, product.product_width.value, product.product_height.value,
            )) if all(value is not None for value in (
                product.product_length.value, product.product_width.value, product.product_height.value,
            )) else "",
        }
        for field in ("spu", "title", "sku", "price"):
            if values[field] in (None, ""):
                issues.append(ValidationIssue(
                    level=IssueLevel.ERROR, code="EXPORT_REQUIRED_FIELD",
                    message=f"跨境导出必填字段为空：{field}", product_id=product.id,
                    field=field, sku=sku.sku.value, excel_row=first_excel_row + index,
                ))
        rows.append(values)
    return rows, issues


def _write_rows(template: Path, mapping: dict[str, Any], destination: Path, rows: list[dict[str, Any]]) -> None:
    with atomic_output_path(destination) as temporary:
        shutil.copy2(template, temporary)
        workbook = load_workbook(temporary)
        try:
            sheet = workbook[str(mapping.get("sheet", "0"))]
            start_row = int(mapping.get("data_start_row", 3))
            columns = {key: int(value) for key, value in mapping["columns"].items()}
            max_column = max(columns.values())
            for row in sheet.iter_rows(
                min_row=start_row, max_row=max(sheet.max_row, start_row), min_col=1, max_col=max_column,
            ):
                for cell in row:
                    cell.value = None
            for offset, values in enumerate(rows):
                row_number = start_row + offset
                _copy_style(sheet, start_row, row_number, max_column)
                for field, column in columns.items():
                    sheet.cell(row_number, column, values.get(field, ""))
            workbook.save(temporary)
        finally:
            workbook.close()


def export_batch(
    batch_id: str,
    products: list[ProductDraft],
    assets_by_product: dict[str, VerifiedAssetUrls],
    output_dir: Path,
    template: Path,
    mapping_path: Path,
    *,
    template_key: str = "amazon-us-v1",
    extra_issues: list[ValidationIssue] | None = None,
) -> dict[str, Any]:
    """按平台模板生成 XLSX，并返回校验汇总。"""

    mapping = json.loads(mapping_path.read_text(encoding="utf-8-sig"))
    actual_hash = hashlib.sha256(template.read_bytes()).hexdigest()
    if mapping.get("template_sha256") != actual_hash:
        raise ValueError("IMPORT_TEMPLATE_VERSION_MISMATCH")
    start_row = int(mapping.get("data_start_row", 3))
    all_rows: list[dict[str, Any]] = []
    ready_rows: list[dict[str, Any]] = []
    issues: list[ValidationIssue] = []
    extra_by_product: dict[str, list[ValidationIssue]] = {}
    for issue in extra_issues or []:
        if issue.product_id is not None:
            extra_by_product.setdefault(str(issue.product_id), []).append(issue)
    ready_product_ids: set[str] = set()
    if template_key == "miaoshou-crossborder-v1":
        row_builder = crossborder_product_rows
    elif template_key == "douyin-miaoshou-v1":
        row_builder = miaoshou_product_rows
    elif template_key == "amazon-us-v1":
        row_builder = product_rows
    else:
        raise ValueError(f"UNSUPPORTED_PLATFORM_TEMPLATE: {template_key}")
    for product in products:
        rows, product_issues = row_builder(
            product, assets_by_product.get(str(product.id), VerifiedAssetUrls()),
            first_excel_row=start_row + len(all_rows),
        )
        product_issues.extend(extra_by_product.get(str(product.id), []))
        all_rows.extend(rows)
        issues.extend(product_issues)
        if not any(item.level == IssueLevel.ERROR for item in product_issues):
            ready_rows.extend(rows)
            ready_product_ids.add(str(product.id))

    report_path = output_dir / f"批次校验报告_{batch_id}.json"
    if template_key in {"douyin-miaoshou-v1", "miaoshou-crossborder-v1"}:
        prefix = "妙手跨境批量导入" if template_key == "miaoshou-crossborder-v1" else "妙手批量导入"
        full_path = output_dir / f"{prefix}.xlsx"
        ready_path = output_dir / f"{prefix}_仅通过校验.xlsx"
        _write_rows(template, mapping, full_path, all_rows)
        _write_rows(template, mapping, ready_path, ready_rows)
        artifacts = {"full": str(full_path), "ready": str(ready_path), "report": str(report_path)}
    else:
        full_path = output_dir / "批量导入结果.xlsx"
        ready_path = output_dir / "批量导入_仅通过校验.xlsx"
        _write_rows(template, mapping, full_path, all_rows)
        _write_rows(template, mapping, ready_path, ready_rows)
        artifacts = {"full": str(full_path), "ready": str(ready_path), "report": str(report_path)}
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
        "artifacts": artifacts,
    }
    save_json(report_path, report)
    return report
