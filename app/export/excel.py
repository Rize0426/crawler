"""写入审计 CSV/Excel，并校验平台导入草稿。"""

from __future__ import annotations

import csv
import json
import shutil
import stat
from copy import copy
from dataclasses import asdict
from pathlib import Path
from typing import Any

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Font, PatternFill

from app.models import Product
from app.paths import IMPORT_MAPPING, IMPORT_TEMPLATE, PRODUCT_FACTS, REFERENCE_IMAGES, SEED_IMAGE
from app.io_utils import atomic_output_path

def load_json_object(path: Path) -> dict[str, Any]:
    """读取 UTF-8 JSON 对象，格式错误时返回带路径的异常。"""

    value = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(value, dict):
        raise ValueError(f"Expected a JSON object: {path}")
    return value


def _has_nonblank_value(value: Any) -> bool:
    """把仅含空白字符的规格值视为空。"""

    return value is not None and bool(str(value).strip())


def load_product_facts(path: Path = PRODUCT_FACTS) -> dict[str, Any]:
    """读取业务事实，缺失值保持为空并由导出校验报告阻塞。"""

    return load_json_object(path)


def load_import_mapping(path: Path = IMPORT_MAPPING) -> dict[str, Any]:
    """读取标准字段到模板列号的版本化映射。"""

    mapping = load_json_object(path)
    if not isinstance(mapping.get("columns"), dict):
        raise ValueError(f"Import mapping must contain a columns object: {path}")
    return mapping


def write_top_csv(products: list[Product], destination: Path) -> None:
    """导出规范化排名记录，供审计或后续处理。"""

    fields = list(asdict(products[0]).keys()) if products else []
    with atomic_output_path(destination) as temporary:
        with temporary.open("w", encoding="utf-8-sig", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=fields)
            writer.writeheader()
            for product in products:
                row = asdict(product)
                row["categories"] = json.dumps(row["categories"], ensure_ascii=False)
                row["image_urls"] = json.dumps(row["image_urls"], ensure_ascii=False)
                writer.writerow(row)


def write_review_excel(
    destination: Path,
    products: list[Product],
    listing: dict[str, Any],
    listing_meta: dict[str, Any],
    image_results: list[dict[str, Any]],
) -> None:
    """创建用于查看排名、文案和图片结果的独立审核工作簿。"""

    workbook = Workbook()
    ranking = workbook.active
    ranking.title = "详情综合Top10"
    ranking.append(["排名", "ASIN", "标题", "bought", "评分", "评论数", "价格", "类目", "文本相似度", "图片相似度", "热度分", "最终分", "置信度", "URL"])
    for index, item in enumerate(products, 1):
        ranking.append([
            index, item.asin, item.title, item.bought_text, item.rating, item.review_count,
            item.price_text, " > ".join(item.categories), item.text_similarity,
            item.image_similarity, item.hot_score, item.final_score, item.confidence, item.url,
        ])
    copy_sheet = workbook.create_sheet("GPT文案审核")
    copy_sheet.append(["字段", "生成内容", "审核结果", "修改意见"])
    copy_sheet.append(["标题", listing.get("title", ""), "待审核", ""])
    bullets = listing.get("bullet_points", [])
    if isinstance(bullets, str):
        bullets = [line for line in bullets.splitlines() if line.strip()]
    for index, bullet in enumerate(bullets, 1):
        copy_sheet.append([f"五点{index}", bullet, "待审核", ""])
    copy_sheet.append(["详情描述", listing.get("description", ""), "待审核", ""])
    copy_sheet.append(["搜索词", listing.get("search_terms", ""), "待审核", ""])
    copy_sheet.append(["GPT状态", json.dumps(listing_meta, ensure_ascii=False), "", ""])
    image_sheet = workbook.create_sheet("图片审核")
    image_sheet.append(["图片槽位", "生成状态", "本地文件", "错误", "审核结果", "修改意见"])
    for item in image_results:
        image_sheet.append([
            item.get("slot"), item.get("ok"), item.get("output", ""), item.get("error", ""),
            "待审核" if item.get("ok") else "生成失败", "",
        ])
    blockers = workbook.create_sheet("阻塞项")
    blockers.append(["级别", "项目", "说明"])
    blockers.append(["阻塞最终导入", "业务字段", "价格、库存、品牌 ID、类目 ID 等必须由 product_facts.json 提供"])
    blockers.append(["阻塞最终导入", "图片 URL", "正式导入必须使用已验证可公开访问的 OSS HTTPS URL"])
    for sheet in workbook.worksheets:
        sheet.freeze_panes = "A2"
        sheet.auto_filter.ref = sheet.dimensions
        for cell in sheet[1]:
            cell.font = Font(bold=True, color="FFFFFF")
            cell.fill = PatternFill("solid", fgColor="1F4E78")
            cell.alignment = Alignment(horizontal="center", vertical="center")
        for column in sheet.columns:
            letter = column[0].column_letter
            width = min(max(len(str(cell.value or "")) for cell in column) + 2, 60)
            sheet.column_dimensions[letter].width = max(width, 12)
            for cell in column:
                cell.alignment = Alignment(vertical="top", wrap_text=True)
    with atomic_output_path(destination) as temporary:
        workbook.save(temporary)
    workbook.close()


def _asset_values(image_results: list[dict[str, Any]], asset_bundle: dict[str, Any] | None) -> dict[str, Any]:
    """根据 OSS 结果或本地结果选择写入模板的图片地址。"""

    sku_by_id: dict[str, str] = {}
    spec_images_by_sku: dict[str, dict[int, str]] = {}
    spec_requested_by_sku: dict[str, set[int]] = {}
    if asset_bundle:
        main_asset = asset_bundle.get("main") or {}
        aggregated = list(asset_bundle.get("detail_images") or asset_bundle.get("banner_images") or [])
        input_assets = list(asset_bundle.get("all_input_assets") or asset_bundle.get("input_assets") or [])
        main = ""
        if main_asset.get("ok") and main_asset.get("role") == "main":
            main = str(main_asset.get("public_url") or main_asset.get("local_path") or "")
        if not main:
            explicit_main = next((
                item for item in input_assets
                if item.get("ok") and item.get("role") == "main"
                and (item.get("public_url") or item.get("local_path"))
            ), None)
            if explicit_main is not None:
                main = str(explicit_main.get("public_url") or explicit_main.get("local_path") or "")
        excluded_roles = {"sku", "spec_1_image", "spec_2_image", "spec_3_image", "style_reference"}
        details = aggregated or [
            item.get("public_url") or item.get("local_path")
            for item in [*input_assets, *(asset_bundle.get("details") or [])]
            if item.get("ok")
            and item.get("role") not in excluded_roles
            and (item.get("public_url") or item.get("local_path"))
        ]
        ordered_details: list[str] = []
        seen_details: set[str] = set()
        for value in ([main] if main else []) + details:
            url = str(value or "").strip()
            if not url or url in seen_details:
                continue
            seen_details.add(url)
            ordered_details.append(url)
        details = ordered_details
        spec_role_indexes = {"spec_1_image": 1, "spec_2_image": 2, "spec_3_image": 3}
        for item in input_assets:
            sku_id = str(item.get("sku_id") or "")
            role = str(item.get("role") or "")
            if not sku_id:
                continue
            if role == "sku" and item.get("ok") and item.get("public_url"):
                sku_by_id[sku_id] = str(item["public_url"])
            spec_index = spec_role_indexes.get(role)
            if spec_index is None:
                continue
            spec_requested_by_sku.setdefault(sku_id, set()).add(spec_index)
            if item.get("ok") and item.get("public_url"):
                spec_images_by_sku.setdefault(sku_id, {})[spec_index] = str(item["public_url"])
    else:
        main = str(SEED_IMAGE.resolve())
        details = [item.get("output") for item in image_results if item.get("ok") and item.get("output")]
    if not details:
        details = [str(path.resolve()) for path in REFERENCE_IMAGES]
    return {
        "main": main,
        "details": details,
        "sku_by_id": sku_by_id,
        "spec_images_by_sku": spec_images_by_sku,
        "spec_requested_by_sku": spec_requested_by_sku,
    }


def _validate_row(row: dict[str, Any], required: list[str], *, public_assets: bool) -> list[str]:
    """校验单行必填字段和图片 HTTPS 要求，返回阻塞原因。"""

    blockers = [field for field in required if row.get(field) in (None, "", [])]
    for field in (
        "main_image", "sku_image", "spec_1_image", "spec_2_image", "spec_3_image",
        "carousel_images", "detail_images",
    ):
        value = str(row.get(field) or "")
        urls = [part.strip() for part in value.split(",") if part.strip()]
        if value and (not urls or any(not url.startswith("https://") for url in urls)):
            blockers.append(f"{field}:https_required")
    if not public_assets:
        blockers.append("oss_public_access")
    return list(dict.fromkeys(blockers))


def _copy_row_style(sheet, source_row: int, target_row: int, max_column: int) -> None:
    """为新增 SKU 行复制模板样式，但不复制示例业务值。"""

    if source_row == target_row:
        return
    sheet.row_dimensions[target_row].height = sheet.row_dimensions[source_row].height
    for column in range(1, max_column + 1):
        source = sheet.cell(source_row, column)
        target = sheet.cell(target_row, column)
        if source.has_style:
            target._style = copy(source._style)
        if source.number_format:
            target.number_format = source.number_format
        if source.alignment:
            target.alignment = copy(source.alignment)


def _write_import_draft_file(
    destination: Path,
    listing: dict[str, Any],
    image_results: list[dict[str, Any]],
    *,
    facts: dict[str, Any] | None = None,
    asset_bundle: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """填写现有模板，并报告阻止文件直接导入的全部问题。"""

    mapping = load_import_mapping()
    product_facts = facts if facts is not None else load_product_facts()
    assets = _asset_values(image_results, asset_bundle)
    shutil.copy2(IMPORT_TEMPLATE, destination)
    destination.chmod(destination.stat().st_mode | stat.S_IWRITE)
    workbook = load_workbook(destination)
    sheet_name = str(mapping.get("sheet") or "0")
    if sheet_name not in workbook.sheetnames:
        workbook.close()
        raise ValueError(f"Import template is missing worksheet: {sheet_name}")
    sheet = workbook[sheet_name]
    start_row = int(mapping.get("data_start_row") or 3)
    columns = {key: int(value) for key, value in mapping["columns"].items()}
    max_column = max(columns.values())
    style_source = start_row
    for row in sheet.iter_rows(min_row=start_row, max_row=sheet.max_row, min_col=1, max_col=max_column):
        for cell in row:
            cell.value = None

    bullets = listing.get("bullet_points", [])
    bullet_text = "\n".join(str(item) for item in bullets) if isinstance(bullets, list) else str(bullets)
    description = f"{bullet_text}\n\n{str(listing.get('description') or '')}".strip()
    skus = product_facts.get("skus") if isinstance(product_facts.get("skus"), list) else []
    rows = skus or [{}]
    public_assets = bool(asset_bundle and asset_bundle.get("public_access_complete"))
    required = [str(item) for item in mapping.get("required_for_import", [])]
    all_blockers: list[str] = []
    for offset, sku in enumerate(rows):
        row_number = start_row + offset
        _copy_row_style(sheet, style_source, row_number, max_column)
        detail_images = ",".join(str(item) for item in assets["details"] if item)
        sku_id = str(sku.get("id") or "")
        spec_values = {index: sku.get(f"spec_{index}", "") for index in (1, 2, 3)}
        mapped_spec_images = assets["spec_images_by_sku"].get(sku_id, {})
        spec_images = {
            index: (
                mapped_spec_images.get(index) or sku.get(f"spec_{index}_image", "")
                if _has_nonblank_value(spec_values[index]) else ""
            )
            for index in (1, 2, 3)
        }
        upload_sku_image = sku.get("upload_sku_image") is True
        sku_image = (
            assets["sku_by_id"].get(sku_id) or sku.get("sku_image", "")
            if upload_sku_image else ""
        )
        values = {
            "spu": product_facts.get("spu", ""),
            "title": str(listing.get("title") or "")[:150],
            "category_id": product_facts.get("category_id", ""),
            "main_image": assets["main"],
            "weight_kg": product_facts.get("weight_kg"),
            "product_dimensions_cm": product_facts.get("product_dimensions_cm", ""),
            "spec_1": spec_values[1],
            "spec_1_image": spec_images[1],
            "spec_2": spec_values[2],
            "spec_2_image": spec_images[2],
            "spec_3": spec_values[3],
            "spec_3_image": spec_images[3],
            "sku": sku.get("sku", ""),
            "sku_image": sku_image,
            "price": sku.get("price"),
            "inventory": sku.get("inventory"),
            "carousel_images": detail_images,
            "detail_images": detail_images,
            "description": description,
            "brand_id": product_facts.get("brand_id", ""),
            "size_template_id": product_facts.get("size_template_id", ""),
            "dangerous_goods_code": product_facts.get("dangerous_goods_code"),
        }
        blockers = _validate_row(values, required, public_assets=public_assets)
        if upload_sku_image and not sku_image:
            blockers.append("sku_image:selected_but_unavailable")
        requested_specs = assets["spec_requested_by_sku"].get(sku_id, set())
        blockers.extend(
            f"spec_{index}_image:selected_but_unavailable"
            for index in requested_specs
            if _has_nonblank_value(spec_values[index]) and not spec_images[index]
        )
        all_blockers.extend(f"row {row_number}: {blocker}" for blocker in blockers)
        for field, column in columns.items():
            sheet.cell(row_number, column, values.get(field, ""))
    workbook.save(destination)
    workbook.close()
    return {
        "ok": True,
        "rows": len(rows),
        "mapping_version": mapping.get("version"),
        "import_ready": not all_blockers,
        "blockers": all_blockers,
        "output": str(destination.resolve()),
    }


def write_import_draft(
    destination: Path,
    listing: dict[str, Any],
    image_results: list[dict[str, Any]],
    *,
    facts: dict[str, Any] | None = None,
    asset_bundle: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """原子发布平台导入草稿，失败时继续保留上一份完整文件。"""

    with atomic_output_path(destination) as temporary:
        result = _write_import_draft_file(
            temporary, listing, image_results, facts=facts, asset_bundle=asset_bundle,
        )
    result["output"] = str(destination.resolve())
    return result
