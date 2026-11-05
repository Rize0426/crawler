"""Independent Xiaohongshu Miaoshou workbook and local-image packages."""

from __future__ import annotations

import hashlib
import io
import json
import math
import re
import unicodedata
import zipfile
from collections import Counter
from copy import copy
from pathlib import Path
from typing import Any

from openpyxl import load_workbook
from PIL import Image
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from app.domain.contracts import IssueLevel, ProductDraft
from app.io_utils import atomic_output_path, save_json
from app.paths import resource_path


TEMPLATE = resource_path("miaoshou_xiaohongshu_v1.xlsx")
REPORT_NAME = "xiaohongshu-export.json"
SLOTS = (
    "00_product_main_text", "00_product_main_plain", "01_lifestyle_atmosphere",
    "02_detail_closeup", "03_features_function", "04_dimensions_specs",
)
MAX_PRODUCTS = 100
MAX_BYTES = 300_000_000
CONTRACT_VERSION = "xiaohongshu-zip-v4"
DEFAULT_STOCK = 100


class XiaohongshuSettings(BaseModel):
    """Editable sample defaults, copied into each batch on first save."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    brand: str = Field(default="奇思", max_length=200)
    category: str = Field(default="家居饰品 > 摆件类 > 桌面摆件", max_length=500)
    freight_template: str = Field(default="偏远不包邮不可寄", max_length=200)
    logistics_plan: str = Field(default="自制物流模板（萝岗万达）", max_length=200)
    size: str = Field(default="XL", max_length=80)
    return_policy: str = Field(default="支持", pattern="^(支持|不支持)?$")
    weight_grams: float | None = Field(default=1000, gt=0, allow_inf_nan=False)

    @model_validator(mode="before")
    @classmethod
    def discard_legacy_inventory(cls, value: Any) -> Any:
        # Older batches/clients may still send the removed shared stock setting.
        if isinstance(value, dict):
            return {key: item for key, item in value.items() if key != "inventory"}
        return value


def settings_for_batch(batch: Any) -> XiaohongshuSettings:
    raw = getattr(batch, "export_settings", None)
    return XiaohongshuSettings.model_validate(raw.get("xiaohongshu", {}) if isinstance(raw, dict) else {})


def _value(field: Any) -> Any:
    return getattr(field, "value", None)


def _text(value: Any) -> str:
    return str(value if value is not None else "").strip()


def _path_component(value: str) -> bool:
    return bool(value and value not in {".", ".."} and len(value) <= 160
                and not re.search(r'[<>:"/\\|?*\x00-\x1f]', value)
                and not value.endswith((".", " "))
                and not re.match(r"^(CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\.|$)", value, re.I))


def _path_key(value: str) -> str:
    return unicodedata.normalize("NFC", value).casefold()


def sku_color(sku: Any) -> str:
    for field in (sku.spec_1, sku.spec_2, sku.spec_3):
        text = _text(_value(field))
        if re.match(r"^(颜色|色彩|color|colour)\s*[:：]", text, re.I):
            return re.split(r"[:：]", text, maxsplit=1)[1].strip()
    name = _text(_value(sku.sku_spec_name))
    first = _text(_value(sku.spec_1))
    if name.casefold() in {"颜色", "色彩", "color", "colour", ""}:
        return first if not re.match(r"^(尺码|尺寸|size)\s*[:：]", first, re.I) else ""
    return ""


def export_fingerprint(products: list[ProductDraft], assets: dict[str, dict[str, Path]], settings: XiaohongshuSettings) -> str:
    payload: dict[str, Any] = {"contract": CONTRACT_VERSION, "template": hashlib.sha256(TEMPLATE.read_bytes()).hexdigest(),
                               "settings": settings.model_dump(), "products": []}
    for product in products:
        item = product.model_dump(mode="json", include={"id", "spu", "title", "form_data", "skus", "listing"})
        item["ineligible"] = product.status.value in {"failed", "cancelled"}
        item["images"] = {
            slot: {"path": str(path), "sha256": _image_hash(path)}
            for slot, path in sorted(assets.get(str(product.id), {}).items())
        }
        payload["products"].append(item)
    return hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def _image_hash(path: Path) -> str | None:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None
    except OSError:
        return None


def local_generated_assets(records: list[Any]) -> dict[str, Path]:
    result: dict[str, Path] = {}
    for record in records:
        path = Path(str(record.storage_path))
        slot = str(getattr(record, "slot", "") or path.stem)
        if slot in SLOTS and getattr(record, "origin", "upload") == "generated":
            result[slot] = path
    return result


def _rows(product: ProductDraft, settings: XiaohongshuSettings) -> tuple[list[dict[int, Any]], list[str]]:
    form = product.form_data
    overrides = form.get("xiaohongshu") if isinstance(form.get("xiaohongshu"), dict) else {}
    # Empty product-level shared fields inherit batch defaults. Size and weight
    # belong to the product, never to the shared batch configuration.
    effective = settings.model_dump()
    effective.update({key: value for key, value in overrides.items()
                      if value is not None and (not isinstance(value, str) or value.strip())})
    effective["size"] = _text(overrides.get("size")) or "XL"
    effective["weight_grams"] = overrides.get("weight_grams") if overrides.get("weight_grams") is not None else 1000
    errors = []
    try:
        effective = XiaohongshuSettings.model_validate(effective).model_dump()
    except ValidationError as error:
        return [], ["小红书字段无效：" + "; ".join(".".join(map(str, item["loc"])) for item in error.errors())]
    labels = {"brand": "品牌", "category": "类目", "freight_template": "运费模板", "logistics_plan": "物流方案"}
    for key, label in labels.items():
        if not _text(effective.get(key)):
            errors.append(f"缺少{label}")
    title, spu = _text(_value(product.title)), _text(_value(product.spu))
    attributes = form.get("attributes") if "attributes" in form else form.get("selling_points", product.listing.description.value or "")
    if isinstance(attributes, list):
        attributes = "；".join(map(str, attributes))
    if not title:
        errors.append("缺少商品标题")
    if not _text(attributes):
        errors.append("缺少商品属性")
    if not _path_component(spu):
        errors.append("商品货号为空或包含非法目录字符")
    rows = []
    if not product.skus:
        errors.append("缺少 SKU")
    colors = set()
    for sku in product.skus:
        color = sku_color(sku)
        colors.add(color)
        if not _path_component(color) or color in {"商品图片", "电脑版商品详情图", "手机版商品详情图"}:
            errors.append("SKU 颜色缺失或不能作为图片目录名")
        price = _value(sku.price)
        if isinstance(price, bool) or not isinstance(price, (int, float)) or not math.isfinite(price) or price <= 0:
            errors.append("SKU 售价必须大于零")
        stock = _value(sku.stock)
        stock = DEFAULT_STOCK if stock is None else stock
        if isinstance(stock, bool) or not isinstance(stock, int) or stock < 0:
            errors.append("库存必须是非负整数")
        size = _text(effective.get("size"))
        if not size:
            errors.append("缺少尺码")
        rows.append({
            2: title, 3: effective.get("brand"), 4: effective.get("category"), 5: _text(attributes),
            6: effective.get("freight_template"), 7: effective.get("weight_grams"), 9: spu,
            10: effective.get("return_policy"), 11: price, 12: price, 13: color, 14: size,
            15: stock, 16: effective.get("logistics_plan"), 17: None,
        })
    if len(colors) > 1:
        errors.append("多颜色 SKU 需要逐颜色图片映射，不能将同一组商品图复制成不同颜色")
    return rows, list(dict.fromkeys(errors))


def _workbook_bytes(rows: list[dict[int, Any]], settings: XiaohongshuSettings) -> bytes:
    workbook = load_workbook(TEMPLATE)
    try:
        sheet = workbook.active
        for row in sheet.iter_rows(min_row=3, max_row=max(sheet.max_row, 4), max_col=20):
            for cell in row:
                cell.value = None
        sheet.cell(3, 1, "批量值：")
        sheet.cell(4, 1, "信息录入区域：")
        defaults = {3: settings.brand, 4: settings.category, 6: settings.freight_template,
                    10: settings.return_policy,
                    16: settings.logistics_plan}
        for col, value in defaults.items():
            cell = sheet.cell(3, col, value)
            if isinstance(value, str):
                cell.data_type = "s"
        for index, values in enumerate(rows, start=4):
            for col, value in values.items():
                cell = sheet.cell(index, col)
                cell._style = copy(sheet.cell(4, col)._style)
                cell.value = value
                if isinstance(value, str):
                    cell.data_type = "s"
        output = io.BytesIO()
        workbook.save(output)
        return output.getvalue()
    finally:
        workbook.close()


def _package_bytes(items: list[dict[str, Any]], settings: XiaohongshuSettings) -> bytes:
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("商品数据包/Excel发布商品模板.xlsx", _workbook_bytes([row for item in items for row in item["rows"]], settings))
        for item in items:
            for folder, count in (("商品图片", 2), ("电脑版商品详情图", 6), (item["color"], 6)):
                for index, slot in enumerate(SLOTS[:count], start=1):
                    content = item["image_bytes"][slot]
                    archive.writestr(f"商品数据包/{item['spu']}/{folder}/{index}.jpg", content)
    return output.getvalue()


def export_xiaohongshu(
    products: list[ProductDraft], assets: dict[str, dict[str, Path]], output_dir: Path,
    settings: XiaohongshuSettings, *, extra_issues: list[Any] | None = None,
) -> dict[str, Any]:
    """Validate and pack whole products; never affect Douyin's readiness."""
    output_dir.mkdir(parents=True, exist_ok=True)
    fingerprint = export_fingerprint(products, assets, settings)
    duplicate_spus = Counter(_path_key(_text(_value(product.spu))) for product in products)
    duplicate_titles = Counter(_text(_value(product.title)) for product in products)
    issues: list[dict[str, Any]] = []
    batch_errors: set[str] = set()
    ready = []
    for product in products:
        rows, errors = _rows(product, settings)
        if product.status.value in {"failed", "cancelled"}:
            errors.append("商品处理失败或已取消，不能进入小红书导入包")
        spu = _text(_value(product.spu))
        images = assets.get(str(product.id), {})
        if duplicate_spus[_path_key(spu)] > 1:
            errors.append("商品货号重复，图片目录会冲突")
        if duplicate_titles[_text(_value(product.title))] > 1:
            errors.append("不同商品的标题重复，导入时可能被合并为同一商品")
        for slot in SLOTS:
            path = images.get(slot)
            if path is None or not path.is_file():
                errors.append(f"缺少生成图片 {slot}")
                continue
            try:
                with Image.open(path) as image:
                    image.verify()
            except (OSError, ValueError):
                errors.append(f"生成图片不可读取 {slot}")
        for issue in extra_issues or []:
            if str(issue.product_id) == str(product.id) and issue.level == IssueLevel.ERROR:
                errors.append(issue.message)
        overrides = product.form_data.get("xiaohongshu") or {}
        inherited_errors = {f"缺少{label}" for key, label in {
            "brand": "品牌", "category": "类目", "freight_template": "运费模板", "logistics_plan": "物流方案",
        }.items() if not _text(overrides.get(key)) and not _text(getattr(settings, key))}
        if errors:
            batch_errors.update(message for message in errors if message in inherited_errors)
            product_errors = list(dict.fromkeys(message for message in errors if message not in inherited_errors))
            if product_errors:
                issues.append({"product_id": str(product.id), "spu": spu, "messages": product_errors})
        else:
            image_bytes = {}
            for slot in SLOTS:
                with Image.open(images[slot]) as image:
                    if image.format == "JPEG":
                        content = images[slot].read_bytes()
                    else:
                        converted = io.BytesIO()
                        image.convert("RGB").save(converted, format="JPEG", quality=95)
                        content = converted.getvalue()
                image_bytes[slot] = content
            ready.append({"product_id": str(product.id), "spu": spu, "color": rows[0][13], "rows": rows, "image_bytes": image_bytes})
    if batch_errors:
        issues.insert(0, {"product_id": None, "messages": ["批次公共信息" + message for message in sorted(batch_errors)]})
    # Content-addressed names let the report switch atomically without serving old packages.
    packages = []
    pending: list[dict[str, Any]] = []
    pending_estimate = 0
    def publish(items: list[dict[str, Any]]) -> None:
        if not items:
            return
        content = _package_bytes(items, settings)
        if len(content) > MAX_BYTES:
            if len(items) == 1:
                issues.append({"product_id": items[0]["product_id"], "spu": items[0]["spu"], "messages": ["单商品压缩包超过 300M，无法分包"]})
            else:
                middle = len(items) // 2
                publish(items[:middle])
                publish(items[middle:])
            return
        name = f"小红书妙手导入_{fingerprint[:12]}_{len(packages) + 1:03d}.zip"
        path = output_dir / name
        with atomic_output_path(path) as temporary:
            temporary.write_bytes(content)
        packages.append({"filename": name, "path": str(path.resolve()), "product_count": len(items),
                         "sku_count": sum(len(item["rows"]) for item in items), "bytes": len(content)})

    for item in ready:
        # JPEG data rarely compresses further; bound trial ZIP memory before packing.
        image_bytes = item["image_bytes"]
        estimate = sum(len(value) for value in image_bytes.values()) * 2 + sum(len(image_bytes[slot]) for slot in SLOTS[:2])
        if pending and (len(pending) == MAX_PRODUCTS or pending_estimate + estimate > MAX_BYTES - 1_000_000):
            publish(pending)
            pending = []
            pending_estimate = 0
        pending.append(item)
        pending_estimate += estimate
    publish(pending)
    ready_count = sum(item["product_count"] for item in packages)
    report = {"fingerprint": fingerprint, "contract": CONTRACT_VERSION, "settings": settings.model_dump(),
              "product_count": len(products), "ready_count": ready_count, "issues": issues, "packages": packages,
              "status": "ready" if ready_count and not issues else "partial" if ready_count else "blocked"}
    save_json(output_dir / REPORT_NAME, report)
    return report
