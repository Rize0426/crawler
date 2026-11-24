"""确定性且不调用外部服务的商品导入器。"""

from __future__ import annotations

import hashlib
import json
import mimetypes
import re
import shutil
import stat
import zipfile
from xml.etree import ElementTree
from pathlib import Path, PurePosixPath
from typing import Any, BinaryIO, Protocol

from PIL import Image
from pydantic import BaseModel, Field
import rarfile

from app.config import text_api_endpoint
from app.domain.contracts import AssetRole, FieldSource, InputAsset, ProductDraft, SourceField, SkuDraft
from app.domain.main_image import fill_component_colors, fill_import_sku_colors, fill_main_image_fields
from app.http_client import http_json
from app.importers.listing import (
    extract_bullet_lines,
    looks_like_english,
    parse_listing_text,
)
from app.importers.product_document import (
    document_label, format_product_attributes, overall_dimensions,
    parse_product_sections, without_print_configuration,
)


class ImportLimits(BaseModel):
    max_zip_bytes: int = 100 * 1024 * 1024
    max_uncompressed_bytes: int = 300 * 1024 * 1024
    max_images: int = 50
    max_compression_ratio: float = 100.0
    allowed_image_suffixes: set[str] = Field(default_factory=lambda: {".jpg", ".jpeg", ".png", ".webp"})


_EXECUTABLE_SUFFIXES = {".exe", ".dll", ".bat", ".cmd", ".com", ".msi", ".ps1", ".sh"}
_NESTED_ARCHIVES = {".zip", ".rar", ".7z", ".tar", ".gz"}
_FACT_FIELDS = {
    "spu", "category_id", "brand_id", "dangerous_goods_code", "weight",
    "product_length", "product_width", "product_height", "product_dimensions", "dimension_unit",
    "component_colors", "colors", "size_template_id", "skus", "product_name",
    "main_image_title", "main_image_subtitle", "material",
}

# 商品基础信息的中英文别名；标签归一化后再匹配，兼容常见的表单导出写法。
_FIELD_ALIASES = {
    "title": ("title", "producttitle", "productname", "商品标题", "商品名称", "产品名称", "标题", "英文标题", "englishtitle", "suggestedtitle"),
    "main_image_title": ("mainimagetitle", "main_image_title", "主标题", "主图标题"),
    "main_image_subtitle": ("mainimagesubtitle", "main_image_subtitle", "副标题", "主图副标题"),
    "material": ("material", "材质", "商品材质"),
    "spu": (
        "spu", "spu编码", "商品id", "商品ID", "商品组编码", "商品组id",
        "产品组编码", "styleid", "商品编号", "SPU（商品组编码）",
    ),
    "category_id": ("categoryid", "category_id", "平台类目id", "平台类目编号", "类目id", "类目编号","类目信息","平台类目 ID"),
    "brand_id": ("brandid", "brand_id", "品牌id","品牌ID：", "品牌编号", "品牌名称", "brandname", "brand"),
    "weight": ("weight", "weightkg", "重量", "商品重量", "净重", "毛重"),
    "product_dimensions": ("productdimensions", "product_dimensions", "商品尺寸", "产品尺寸", "本体尺寸", "尺寸"),
    "product_length": ("productlength", "product_length", "商品长度", "产品长度", "长度", "长"),
    "product_width": ("productwidth", "product_width", "商品宽度", "产品宽度", "宽度", "宽"),
    "product_height": ("productheight", "product_height", "商品高度", "产品高度", "高度", "高"),
    "component_colors": (
        "componentcolors", "component_colors", "colors", "colours",
        "商品配色", "组成色", "组成颜色", "固定配色", "颜色", "配色",
    ),
    "size_template_id": ("sizetemplateid", "size_template_id", "尺码模板id", "尺码表id", "尺寸模板id"),
}

# Listing 文案区块的稳定边界；英文栏位必须从英文区块读取，不能用中文区块回退。
_LISTING_SECTION_MARKERS = {
    "title_zh": ("【建议标题｜中文】", "【Suggested Title | English】"),
    "title_en": ("【Suggested Title | English】", "【五点描述｜中文】"),
    "bullets_zh": ("【五点描述｜中文】", "【Bullet Points | English】"),
    "bullets_en": ("【Bullet Points | English】", "【产品描述｜中文】"),
    "description_zh": ("【产品描述｜中文】", "【Product Description | English】"),
    "description_en": ("【Product Description | English】", "【搜索词建议｜中文】"),
    "search_terms_zh": ("【搜索词建议｜中文】", "【Search Terms | English】"),
    "search_terms_en": ("【Search Terms | English】", "【属性建议】"),
}

# 兼容供应商常用的自然语言 Listing 标题；这些标签只用于解析商品文案，
# 不把资产指南中的图片编号误认为五点描述。
_LOOSE_LISTING_HEADERS = {
    "title_en": re.compile(
        r"^(?:english\s+title\s*(?:\(\s*suggested\s*\))?|suggested\s+title(?:\s*\|\s*english)?)\s*(?:[:：]\s*(.*))?$",
        re.I,
    ),
    "title_zh": re.compile(r"^(?:中文标题(?:\s*[（(]\s*建议\s*[）)])?|建议标题)\s*(?:[:：]\s*(.*))?$", re.I),
    "bullets": re.compile(
        r"^(?:五点描述|五点卖点|key\s+bullets?|bullet\s+points?)(?:\s*/\s*(?:五点描述|key\s+bullets?|bullet\s+points?))?\s*(?:[:：]\s*(.*))?$",
        re.I,
    ),
    "description": re.compile(
        r"^(?:详情描述|产品描述|product\s+description)(?:\s*/\s*(?:详情描述|产品描述|product\s+description))?\s*(?:[:：]\s*(.*))?$",
        re.I,
    ),
    "search_terms": re.compile(
        r"^(?:搜索词建议|搜索词|search\s+terms?)(?:\s*/\s*(?:搜索词建议|搜索词|search\s+terms?))?\s*(?:[:：]\s*(.*))?$",
        re.I,
    ),
}
# 合规提示可能带正文，整行都应作为区块边界而不是搜索词的一部分。
_LOOSE_LISTING_STOP = re.compile(r"^(?:合规提示|compliance(?:\s+notes?)?|属性建议|attributes?)(?:\s*[:：].*)?$", re.I)


def _loose_listing_sections(text: str, filename: str = "") -> dict[str, str]:
    """兼容旧私有调用名，实际使用统一的导入层 Listing 解析器。"""

    parsed = parse_listing_text(text, filename=filename)
    sections: dict[str, str] = {}
    for field in ("title", "description", "search_terms"):
        for language in ("en", "zh"):
            value = str(parsed.get(f"{field}_{language}") or "").strip()
            if value:
                sections[f"{field}_{language}"] = value
    for language in ("en", "zh"):
        value = str(parsed.get(f"bullets_{language}") or "").strip()
        if value:
            sections[f"bullets_{language}"] = value
    sections["description"] = str(parsed.get("description_en") or parsed.get("description_zh") or "").strip()
    sections["search_terms"] = str(parsed.get("search_terms_en") or parsed.get("search_terms_zh") or "").strip()
    # 旧调用方按“bullets”取值，再自行判断正文语言；优先保留英文区块。
    sections["bullets"] = str(parsed.get("bullets_en") or parsed.get("bullets_zh") or "").strip()
    if parsed.get("is_asset_guide"):
        sections["is_asset_guide"] = "1"
    return {key: value for key, value in sections.items() if value}


def _numbered_bullet_values(value: str) -> list[str]:
    """只提取带 1-5 序号的卖点行，避免把资产指南的普通说明当成 Listing。"""

    result: list[str] = []
    for line in str(value or "").splitlines():
        match = re.match(r"^\s*(?:bullet\s*)?([1-5])[.、:：)]\s*(.+)$", line, re.I)
        if match:
            result.append(match.group(2).strip())
    return result[:5]


def _listing_section(text: str, name: str) -> str:
    """按明确区块边界提取 Listing 内容，缺少区块时返回空字符串。"""

    start, end = _LISTING_SECTION_MARKERS[name]
    match = re.search(
        re.escape(start) + r"\s*(.*?)\s*" + re.escape(end),
        text,
        flags=re.S,
    )
    return match.group(1).strip() if match else ""


def _looks_like_english_text(value: Any) -> bool:
    """判断兼容旧格式的标题是否足够像英文，阻止中文值进入英文栏位。"""

    return looks_like_english(value)


def _sku_value_from_line(label: str, value: str, field_name: str) -> Any:
    """从带 SKU 前缀的标签中提取规范字段值。"""

    normalized = _normalize_label(label)
    if field_name == "sku":
        return value.strip()
    # 价格/库存标签通常包含完整 SKU 名称，例如“商品SKU-001-S价格”。
    if field_name == "price" and normalized.endswith("价格"):
        return _clean_number(value, minimum=0)
    if field_name == "stock" and (normalized.endswith("库存") or normalized.endswith("数量")):
        return _clean_number(value, minimum=0, maximum=99999, integer=True)
    return value.strip()


_SKU_ATTRIBUTE_NAMES = {"颜色", "色彩", "尺码", "尺寸", "款式", "型号", "材质", "规格"}
_COLOR_VALUE_ENDING = re.compile(r"(?:色|红|橙|黄|绿|青|蓝|紫|粉|棕|褐|黑|白|灰|金|银)$")


def _legacy_color_spec_name(value: str) -> bool:
    if value in _SKU_ATTRIBUTE_NAMES:
        return False
    parts = [part.strip() for part in re.split(r"[,，、;/；|]+", value) if part.strip()]
    return bool(parts) and all(_COLOR_VALUE_ENDING.search(part) for part in parts)


def _normalize_import_sku(sku: SkuDraft, source_file: str) -> SkuDraft:
    """导入时区分属性名称和值，并标记可识别的旧版错列。"""

    name = str(sku.sku_spec_name.value or "").strip()
    spec_1 = str(sku.spec_1.value or "").strip()
    legacy_value = name and name not in _SKU_ATTRIBUTE_NAMES and (
        name == spec_1 or _legacy_color_spec_name(name)
    )
    if legacy_value:
        if not spec_1:
            sku.spec_1 = sku.sku_spec_name.model_copy(deep=True)
        warning = f"原文件将“{name}”写在 SKU规格名称，已按旧格式迁移为“颜色”；请核对规格1。"
        sku.sku_spec_name = SourceField[str](
            value="颜色", source=FieldSource.DEFAULT, source_file=source_file,
            confirmed=False, warnings=[warning],
        )
    elif not name and spec_1:
        sku.sku_spec_name = SourceField[str](
            value="颜色", source=FieldSource.DEFAULT, source_file=source_file, confirmed=False,
        )
    return sku


def _parse_txt_skus(lines: list[str], source_file: str) -> list[SkuDraft]:
    """按 SKU 编号分组解析规格、价格和库存，支持标签归一化及任意顺序。"""

    records: list[dict[str, Any]] = []
    current: dict[str, Any] = {}
    # 标签归一化后匹配，兼容“商品SKU编号/商品 SKU 编号”等写法。
    sku_header = re.compile(r"^([^:：]{1,100})\s*[:：]\s*(.+)$")
    sku_spec_name_labels = {"sku规格名称", "规格名称", "skuspecname"}
    spec_1_labels = {"规格1", "规格1名称", "spec1", "spec1name", "specification1"}
    spec_2_labels = {"规格2", "规格2名称", "spec2", "spec2name", "specification2"}
    spec_3_labels = {"规格3", "规格3名称", "spec3", "spec3name", "specification3"}

    def is_sku_code_label(normalized: str) -> bool:
        return normalized in {
            "商品sk编号", "商品sku", "商品sku编号", "商品sku编码", "sk编号", "sku编号", "sku编码", "sku",
        } or (
            normalized.startswith("商品sku") and normalized.endswith(("编号", "编码"))
        )

    parsed_lines: list[tuple[str, str, str]] = []
    for raw_line in lines:
        match = sku_header.match(document_label(raw_line))
        if match:
            label, raw_value = match.group(1).strip(), match.group(2).strip()
            parsed_lines.append((_normalize_label(label), label, raw_value))
    first_record_label = next((
        normalized for normalized, _label, _value in parsed_lines
        if is_sku_code_label(normalized)
        or normalized in sku_spec_name_labels | spec_1_labels
    ), "")
    # 两种供应商文档都存在：有些以 SKU 编码开头，有些把规格列放在编码之前。
    sku_starts_record = is_sku_code_label(first_record_label)

    def finish_current() -> None:
        nonlocal current
        if current.get("sku"):
            records.append(current)
        current = {}

    for normalized, label, raw_value in parsed_lines:
        value = raw_value.strip().strip('"“”')
        if is_sku_code_label(normalized):
            if current.get("sku"):
                finish_current()
            current["sku"] = value
            continue
        if normalized in sku_spec_name_labels:
            if current.get("sku_spec_name") or (not sku_starts_record and current.get("sku")):
                finish_current()
            current["sku_spec_name"] = value
            continue
        if normalized in spec_1_labels:
            if current.get("spec_1") or (not sku_starts_record and current.get("sku")):
                finish_current()
            current["spec_1"] = value
        elif normalized in spec_2_labels:
            current["spec_2"] = value
        elif normalized in spec_3_labels:
            current["spec_3"] = value
        elif normalized.endswith("价格") or normalized in {"价格", "售价", "price"}:
            current["price"] = _sku_value_from_line(label, raw_value, "price")
        elif normalized.endswith("库存") or normalized.endswith("数量") or normalized in {"库存", "stock", "inventory"}:
            current["stock"] = _sku_value_from_line(label, raw_value, "stock")
    finish_current()

    result: list[SkuDraft] = []
    seen: set[str] = set()
    for record in records:
        sku_value = str(record.get("sku") or "").strip()
        if not sku_value or sku_value in seen:
            continue
        seen.add(sku_value)
        sku = SkuDraft()
        for field_name in ("sku", "sku_spec_name", "spec_1", "spec_2", "spec_3", "price", "stock"):
            if record.get(field_name) not in (None, ""):
                setattr(sku, field_name, _source(record[field_name], source_file))
        result.append(_normalize_import_sku(sku, source_file))
    return result


_MIAOSHOU_ATTRIBUTE_LABELS = {
    "产品特色": "产品特色",
    "商品特色": "商品特色",
    "核心卖点": "核心卖点",
    "卖点": "卖点",
    "材质": "材质",
    "适用场景": "适用场景",
    "适用人群用途": "适用人群/用途",
    "适用人群": "适用人群",
    "用途": "用途",
}


def parse_miaoshou_attributes(lines: list[str]) -> str:
    """从妙手 TXT 的明确标签提取商品属性，不把相邻未知正文误并入。"""

    direct_values: list[str] = []
    labeled_values: list[str] = []
    for raw_line in lines:
        match = re.match(r"^([^:：]{1,60})\s*[:：]\s*(.*)$", raw_line.strip())
        if not match:
            continue
        label, value = match.group(1).strip(), match.group(2).strip()
        if not value:
            continue
        normalized = _normalize_label(label)
        if normalized == "商品属性":
            direct_values.append(value)
            continue
        canonical = _MIAOSHOU_ATTRIBUTE_LABELS.get(normalized)
        if canonical:
            labeled_values.append(f"{canonical}：{value}")
    return "\n".join(dict.fromkeys([*direct_values, *labeled_values]))


def _normalize_label(value: str) -> str:
    """归一化字段标签，去除空格、下划线和中英文标点后再做别名匹配。"""

    return re.sub(r"[\s_\-:：()（）./]+", "", str(value or "").strip().lower())


def _alias_field(label: str) -> str | None:
    """查找标准字段别名，未知标签交给兼容标题/卖点解析。"""

    normalized = _normalize_label(label)
    for field_name, aliases in _FIELD_ALIASES.items():
        if normalized in {_normalize_label(alias) for alias in aliases}:
            return field_name
    return None


def _clean_number(value: Any, *, minimum: float | None = None, maximum: float | None = None, integer: bool = False) -> int | float | None:
    """从带单位、逗号或中文说明的文本中提取首个数值，并执行边界校验。"""

    if value in (None, "") or isinstance(value, bool):
        return None
    match = re.search(r"[-+]?\d+(?:[.,]\d+)?", str(value).replace(",", ""))
    if not match:
        return None
    try:
        number = float(match.group(0))
    except ValueError:
        return None
    if (minimum is not None and number < minimum) or (maximum is not None and number > maximum):
        return None
    return int(number) if integer and number.is_integer() else number


def _dimension_values(value: Any) -> tuple[float, float, float] | None:
    """解析 100x50x20 mm/cm 等商品尺寸，并统一换算为领域契约要求的毫米。"""

    if value in (None, ""):
        return None
    numbers = re.findall(r"[-+]?\d+(?:[.,]\d+)?", str(value).replace(",", ""))
    if len(numbers) < 3:
        return None
    try:
        values = tuple(float(item) for item in numbers[:3])
    except ValueError:
        return None
    raw = str(value).lower()
    factor = 10.0 if "cm" in raw or "厘米" in raw else 1000.0 if "米" in raw else 1.0
    return tuple(item * factor for item in values)  # type: ignore[return-value]


def apply_fact_fields(draft: ProductDraft, values: dict[str, Any] | None, *, source_file: str = "light_model", source: FieldSource = FieldSource.LLM) -> ProductDraft:
    """把本地/轻量模型补全的基础事实写入空字段，已存在值仍走冲突保护。"""

    if not isinstance(values, dict):
        return draft

    def fill(name: str, value: Any, *, minimum: float | None = None, maximum: float | None = None, integer: bool = False) -> None:
        field = getattr(draft, name)
        cleaned = _clean_number(value, minimum=minimum, maximum=maximum, integer=integer) if name in {"category_id", "brand_id", "size_template_id", "weight", "product_length", "product_width", "product_height"} else value
        if cleaned in (None, ""):
            return
        # 平台 ID 在领域契约中以字符串保存，避免 Excel/JSON 改写前导零。
        if name in {"category_id", "brand_id", "size_template_id"}:
            cleaned = str(int(cleaned))
        incoming = _source(cleaned, source_file, source)
        setattr(draft, name, _merge_field(field, incoming, name, draft))

    fill("spu", values.get("spu"))
    fill("category_id", values.get("category_id"), minimum=1, maximum=99999, integer=True)
    fill("brand_id", values.get("brand_id"), minimum=0, maximum=999999, integer=True)
    fill("weight", values.get("weight_kg", values.get("weight")), minimum=0)
    fill("size_template_id", values.get("size_template_id"), minimum=0, maximum=999999, integer=True)
    parsed_dimensions = _dimension_values(values.get("product_dimensions") or values.get("dimensions"))
    if parsed_dimensions:
        for name, number in zip(("product_length", "product_width", "product_height"), parsed_dimensions):
            fill(name, number, minimum=0)
    for name in ("product_length", "product_width", "product_height"):
        if getattr(draft, name).value in (None, ""):
            fill(name, values.get(name), minimum=0)
    fill_component_colors(draft, values.get("component_colors", values.get("colors")))
    fill_main_image_fields(draft, values, source=source, source_file=source_file)
    return draft


def missing_fact_fields(draft: ProductDraft) -> list[str]:
    """返回仍为空的基础事实字段，供轻量模型只做定向补全。"""

    # 尺码模板 ID 是可选字段，缺失时不应触发网络补全请求。
    fields = {
        "spu": draft.spu.value,
        "category_id": draft.category_id.value,
        "brand_id": draft.brand_id.value,
        "weight": draft.weight.value,
        "product_length": draft.product_length.value,
        "product_width": draft.product_width.value,
        "product_height": draft.product_height.value,
    }
    return [name for name, value in fields.items() if value in (None, "")]


def complete_missing_fields(
    draft: ProductDraft,
    text: str,
    config: dict[str, str] | None = None,
    *,
    source_file: str = "light_model",
    form_profile: str = "amazon-us-v1",
    allow_model: bool = True,
) -> tuple[ProductDraft, dict[str, Any]]:
    """仅针对缺失字段调用轻量模型，失败时保留本地解析结果并返回审计信息。"""

    local_values: dict[str, Any] = {}
    for raw_line in str(text or "").splitlines():
        match = re.match(r"^([^:：]{1,60})\s*[:：]\s*(.+)$", raw_line.strip())
        if not match:
            continue
        field_name = _alias_field(document_label(match.group(1)))
        if field_name:
            local_values[field_name] = match.group(2).strip()
    if "dimension_details" in draft.form_data:
        local_values.pop("product_dimensions", None)
    apply_fact_fields(draft, local_values, source_file=source_file, source=FieldSource.TXT)
    attributes = parse_miaoshou_attributes(str(text or "").splitlines())
    if attributes and "attributes" not in draft.form_data:
        draft.form_data["attributes"] = attributes

    if form_profile == "miaoshou-v1":
        title = str(draft.form_data.get("title_zh") or "").strip()
        if title and draft.title.value in (None, ""):
            draft.title = _source(title, source_file, FieldSource.TXT)
        required: dict[str, Any] = {
            "spu": draft.spu.value,
            "title": draft.title.value,
        }
        for index, sku in enumerate(draft.skus):
            required.update({
                f"skus.{index}.sku": sku.sku.value,
                f"skus.{index}.price": sku.price.value,
                f"skus.{index}.stock": sku.stock.value,
            })
        missing = [name for name, value in required.items() if value in (None, "")]
        return draft, {
            "profile": form_profile,
            "requested_fields": missing,
            "remaining_fields": missing,
            "model": None,
            "called": False,
            "ok": not missing,
            "reason": "deterministic_template_parser",
        }

    missing = missing_fact_fields(draft)
    audit: dict[str, Any] = {
        "requested_fields": missing,
        "model": None,
        "called": False,
        "ok": not missing,
    }
    if not missing:
        return draft, audit
    if not allow_model:
        audit.update(reason="deferred_to_image_analysis", remaining_fields=missing)
        return draft, audit
    # Missing platform IDs are not evidence that a model can infer their values.
    text = str(text or "")
    requested = []
    if re.search(
        r"(?:\bweight\b|重量|净重|毛重)\s*[:：=]?\s*(?:约|大约|about\s*)?\d"
        r"|\d+(?:\.\d+)?\s*(?:kg\b|g\b|grams?\b|千克|公斤|克)", text, re.I,
    ):
        requested.extend(name for name in missing if name == "weight")
    if ("dimension_details" not in draft.form_data and re.search(
        r"(?:\bdimensions?\b|\blength\b|\bwidth\b|\bheight\b|尺寸|长度|宽度|高度|长|宽|高)"
        r"\s*[:：=]?\s*(?:约|大约|about\s*)?\d|\d+(?:\.\d+)?\s*(?:mm\b|cm\b|毫米|厘米)", text, re.I,
    )):
        requested.extend(name for name in missing if name in {"product_length", "product_width", "product_height"})
    if not requested:
        audit.update(reason="no_extractable_source_evidence", requested_fields=[], remaining_fields=missing)
        return draft, audit
    audit["requested_fields"] = requested
    from app.config import normalize_model_config, text_api_style

    settings = normalize_model_config(config or {})
    base_url = (settings.get("AIHUB_BASE_URL") or settings.get("AIHUB_IMAGE_BASE_URL") or "").rstrip("/")
    api_key = settings.get("AIHUB_API_KEY") or settings.get("AIHUB_IMAGE_API_KEY") or ""
    model = (
        settings.get("AIHUB_LIGHT_TEXT_MODEL") or settings.get("AIHUB_TEXT_MODEL") or "gpt-4o-mini"
    ).strip()
    if not base_url or not api_key or not model:
        audit["reason"] = "light_model_not_configured"
        return draft, audit
    prompt = (
        "只从以下商品资料中抽取指定字段，不要猜测；只返回 JSON 对象，键名必须来自字段列表。"
        "重量按千克、商品长宽高按毫米返回；保留未知值为空，不能推算。"
        f"字段列表：{json.dumps(requested, ensure_ascii=False)}\n商品资料：\n{text}"
    )
    audit.update({"model": model, "called": True})
    try:
        style = text_api_style(settings)
        payload = {
                "model": model,
                "input" if style == "responses" else "messages": [
                    {"role": "system", "content": "Return one JSON object only."},
                    {"role": "user", "content": prompt},
                ],
            }
        if style != "responses":
            payload.update(temperature=0, max_tokens=300)
        response = http_json(
            text_api_endpoint(base_url, style),
            payload=payload,
            api_key=api_key,
            timeout=15,
            retries=0,
        )
        from app.generation.text import _response_text

        content = _response_text(response)
        match = re.search(r"\{.*\}", str(content), re.S)
        values = json.loads(match.group(0)) if match else {}
        values = {name: values[name] for name in requested if isinstance(values, dict) and name in values}
        apply_fact_fields(draft, values, source_file=source_file, source=FieldSource.LLM)
        audit["ok"] = not missing_fact_fields(draft)
        audit["remaining_fields"] = missing_fact_fields(draft)
    except Exception as error:
        audit.update({"ok": False, "error": str(error)[:300], "remaining_fields": missing_fact_fields(draft)})
    return draft, audit


def _read_text(path: Path) -> str:
    if path.suffix.lower() == ".docx":
        namespace = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
        try:
            with zipfile.ZipFile(path) as archive:
                member = archive.getinfo("word/document.xml")
                if member.file_size > 10 * 1024 * 1024:
                    raise ValueError(f"DOCX_TEXT_TOO_LARGE: {path.name}")
                root = ElementTree.fromstring(archive.read(member))
            paragraphs = []
            for paragraph in root.iter(f"{namespace}p"):
                text = "".join(
                    node.text or "" if node.tag == f"{namespace}t" else
                    "\t" if node.tag == f"{namespace}tab" else "\n"
                    for node in paragraph.iter()
                    if node.tag in {f"{namespace}t", f"{namespace}tab", f"{namespace}br", f"{namespace}cr"}
                )
                paragraphs.append(text)
            return without_print_configuration("\n".join(paragraphs))
        except (zipfile.BadZipFile, KeyError, ElementTree.ParseError) as error:
            raise ValueError(f"DOCX_INVALID: {path.name}") from error
    raw = path.read_bytes()
    for encoding in ("utf-8-sig", "gb18030"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise ValueError(f"TXT_ENCODING_UNSUPPORTED: {path.name}")


def merge_txt_context(paths: list[Path]) -> str:
    """按稳定顺序合并 TXT/DOCX，保留文件边界供视觉解析和审计使用。"""

    sections: list[str] = []
    for path in sorted(paths):
        sections.append(f"===== {path.name} =====\n{_read_text(path).strip()}")
    return "\n\n".join(section for section in sections if section.strip())


def import_content_sha256(path: Path) -> str:
    """计算导入文件或散装文件组的稳定摘要，用于批次内重复上传判断。"""

    files = [path] if path.is_file() else sorted(item for item in path.iterdir() if item.is_file())
    fingerprints: list[tuple[str, bytes]] = []
    for item in files:
        file_digest = hashlib.sha256()
        with item.open("rb") as source:
            while chunk := source.read(1024 * 1024):
                file_digest.update(chunk)
        fingerprints.append((item.suffix, file_digest.digest()))
    return import_fingerprint_sha256(fingerprints)


def import_fingerprint_sha256(files: list[tuple[str, bytes]]) -> str:
    """Combine streamed file hashes using the existing order-independent format."""

    digest = hashlib.sha256()
    fingerprints = [
        suffix.lower().encode("ascii", errors="ignore") + file_digest
        for suffix, file_digest in files
    ]
    for fingerprint in sorted(fingerprints):
        digest.update(fingerprint)
    return digest.hexdigest()


def _source(value: Any, source_file: str, source: FieldSource = FieldSource.TXT) -> SourceField[Any]:
    return SourceField(value=value, source=source, source_file=source_file, confidence=1.0, confirmed=source != FieldSource.TXT)


def _merge_field(current: SourceField[Any], incoming: SourceField[Any], field_name: str, draft: ProductDraft) -> SourceField[Any]:
    """只填空值；已有人工值或不同非空值时记录冲突。"""

    if current.source == FieldSource.MANUAL and current.value in (None, ""):
        return current
    if current.value in (None, ""):
        return incoming
    if incoming.value not in (None, "") and current.value != incoming.value:
        draft.conflicts.append(field_name)
        current.warnings.append(f"导入值与当前值冲突: {incoming.value}")
    return current


def import_txt(path: Path, draft: ProductDraft | None = None) -> ProductDraft:
    """解析 TXT/DOCX 的 Listing、基础事实和任意数量的 SKU 变体。"""

    result = draft or ProductDraft()
    text = _read_text(path)
    lines = [line.strip() for line in text.splitlines()]
    document_sections = parse_product_sections(text) if path.suffix.lower() == ".docx" else {}
    # 先解析显式键值事实；标题/卖点仍由下方兼容解析器处理。
    fact_values: dict[str, Any] = {}
    for raw_line in lines:
        match = re.match(r"^([^:：]{1,60})\s*[:：]\s*(.+)$", raw_line)
        if not match:
            continue
        field_name = _alias_field(document_label(match.group(1)))
        if field_name and not (path.suffix.lower() == ".docx" and field_name == "product_dimensions"):
            fact_values[field_name] = match.group(2).strip()
        if _normalize_label(document_label(match.group(1))) in {"productname", "商品名称", "产品名称"}:
            fact_values["product_name"] = match.group(2).strip()
    apply_fact_fields(result, fact_values, source_file=path.name, source=FieldSource.TXT)
    if document_sections:
        for field, value in document_sections.items():
            if value:
                result.form_data.setdefault(field, value)
        product_name = document_sections.get("product_name", "")
        if product_name:
            result.form_data.setdefault("title_zh", product_name)
        dimensions = overall_dimensions(document_sections.get("dimension_details", ""))
        if dimensions:
            apply_fact_fields(result, dict(zip(
                ("product_length", "product_width", "product_height"), dimensions,
            )), source_file=path.name, source=FieldSource.TXT)
        attributes = format_product_attributes(document_sections)
        if attributes:
            result.form_data.setdefault("attributes", attributes)

    # 精确绑定双语区块，并兼容“English title (suggested)”等无方括号写法。
    # 英文栏位只接受英文内容；中文正文先留在 form_data，交给后续翻译链路处理。
    loose_sections = _loose_listing_sections(text, path.name)
    title_en = _listing_section(text, "title_en") or loose_sections.get("title_en", "")
    title_zh = _listing_section(text, "title_zh") or loose_sections.get("title_zh", "")
    exact_bullets_en = _listing_section(text, "bullets_en")
    loose_bullets = loose_sections.get("bullets", "")
    bullets_en = exact_bullets_en or loose_sections.get("bullets_en", "")
    bullets_zh = _listing_section(text, "bullets_zh") or loose_sections.get("bullets_zh", "")
    description_en = _listing_section(text, "description_en")
    description_zh = _listing_section(text, "description_zh")
    search_terms_en = _listing_section(text, "search_terms_en")
    search_terms_zh = _listing_section(text, "search_terms_zh")

    # 即使供应商把标签写成 English，也要按正文校验语言，防止中文误入英文栏位。
    if title_en and not _looks_like_english_text(title_en):
        title_zh = title_zh or title_en
        title_en = ""
    if bullets_en:
        english_bullets = extract_bullet_lines(bullets_en)
        if english_bullets and not all(_looks_like_english_text(item) for item in english_bullets):
            bullets_zh = bullets_zh or bullets_en
            bullets_en = ""
    if description_en and not _looks_like_english_text(description_en):
        description_zh = description_zh or description_en
        description_en = ""
    if search_terms_en and not _looks_like_english_text(search_terms_en):
        search_terms_zh = search_terms_zh or search_terms_en
        search_terms_en = ""

    # 无方括号区块的正文语言由内容判定；混合标题“详情描述 / Product description”
    # 可能仍然跟随中文正文，因此不能仅凭标题中的 English 判断。
    if loose_bullets:
        loose_bullet_values = extract_bullet_lines(loose_bullets)
        if loose_bullet_values and all(_looks_like_english_text(item) for item in loose_bullet_values):
            bullets_en = "\n".join(f"{index}. {item}" for index, item in enumerate(loose_bullet_values, 1))
        elif loose_bullet_values:
            bullets_zh = "\n".join(f"{index}. {item}" for index, item in enumerate(loose_bullet_values, 1))
    loose_description = loose_sections.get("description", "")
    if loose_description:
        if _looks_like_english_text(loose_description):
            description_en = loose_description
        else:
            description_zh = loose_description
    loose_search_terms = loose_sections.get("search_terms", "")
    if loose_search_terms:
        if _looks_like_english_text(loose_search_terms):
            search_terms_en = loose_search_terms
        else:
            search_terms_zh = loose_search_terms
    if title_en:
        incoming = _source(title_en, path.name)
        result.listing.english_title = _merge_field(
            result.listing.english_title, incoming, "listing.english_title", result,
        )
        # 商品标题是当前模板的英文主标题字段；与 Listing 英文标题保持同一事实来源。
        result.title = _merge_field(result.title, incoming, "title", result)
    elif fact_values.get("title") and _looks_like_english_text(fact_values["title"]):
        incoming = _source(str(fact_values["title"]).strip(), path.name)
        result.title = _merge_field(result.title, incoming, "title", result)
        result.listing.english_title = _merge_field(
            result.listing.english_title, incoming, "listing.english_title", result,
        )

    # 中文字段只作为翻译链路的输入，不覆盖英文 Listing 字段。
    if title_zh:
        result.form_data.setdefault("title_zh", title_zh)
    if bullets_zh:
        result.form_data.setdefault("bullets_zh", extract_bullet_lines(bullets_zh) or bullets_zh)
    if description_zh:
        result.form_data.setdefault("description_zh", description_zh)
    if search_terms_zh:
        result.form_data.setdefault("search_terms_zh", search_terms_zh)
    attributes = parse_miaoshou_attributes(lines)
    if attributes:
        result.form_data.setdefault("attributes", attributes)
    result.listing.raw_text = text
    if title_en:
        title_line = next(
            (
                index for index, line in enumerate(lines, 1)
                if line == title_en.splitlines()[0]
            ),
            0,
        )
        result.listing.source_lines["english_title"] = [title_line] if title_line else []

    # 标准区块和自然语言区块都统一去掉 1-5 展示序号，避免序号进入 Excel 文案。
    bullet_lines = extract_bullet_lines(bullets_en)
    for index, value in enumerate(bullet_lines[:5]):
        current = result.listing.bullet_points[index]
        result.listing.bullet_points[index] = _merge_field(
            current, _source(value, path.name), f"listing.bullet_points.{index}", result,
        )
        result.listing.source_lines[f"bullet_{index + 1}"] = [
            line_number for line_number, line in enumerate(lines, 1)
            if line.strip().endswith(value)
        ][:1]
    if description_en:
        result.listing.description = _merge_field(
            result.listing.description, _source(description_en, path.name),
            "listing.description", result,
        )
    if search_terms_en:
        result.listing.search_terms = _merge_field(
            result.listing.search_terms, _source(search_terms_en, path.name),
            "listing.search_terms", result,
        )

    # 没有标准区块的旧 TXT 仍支持“标题 + 1-5 五点”简化格式；
    # 必须先识别到标题，防止 amazon_asset_guide.txt 的图片编号污染五点。
    if not title_en and not bullets_en:
        title_patterns = [
            re.compile(r"^(?:Suggested Title(?:\s*\|\s*English)?|English Title|English title\s*\(\s*suggested\s*\)|标题|英文标题)\s*[:：]\s*(.+)$", re.I),
            re.compile(r"^Title\s*[:：]\s*(.+)$", re.I),
        ]
        bullet_pattern = re.compile(r"^(?:Bullet\s*)?([1-5])\s*[.、:：)]\s*(.+)$", re.I)
        legacy_title: str | None = None
        legacy_bullets: dict[int, str] = {}
        for line in lines:
            if not line:
                continue
            if legacy_title is None:
                for pattern in title_patterns:
                    match = pattern.match(line)
                    if match:
                        legacy_title = match.group(1).strip()
                        break
            match = bullet_pattern.match(line)
            if match and legacy_title:
                legacy_bullets[int(match.group(1))] = match.group(2).strip()
        if legacy_title and _looks_like_english_text(legacy_title):
            incoming = _source(legacy_title, path.name)
            result.title = _merge_field(result.title, incoming, "title", result)
            result.listing.english_title = _merge_field(
                result.listing.english_title, incoming, "listing.english_title", result,
            )
        if legacy_title and _looks_like_english_text(legacy_title):
            for index, value in legacy_bullets.items():
                result.listing.bullet_points[index - 1] = _merge_field(
                    result.listing.bullet_points[index - 1], _source(value, path.name),
                    f"listing.bullet_points.{index - 1}", result,
                )
        elif legacy_bullets:
            # 旧格式中文卖点没有英文栏位时同样保留给翻译链路。
            result.form_data.setdefault("bullets_zh", [value for _, value in sorted(legacy_bullets.items())])

    # 同一 TXT 中存在多个 SKU 块时替换默认空行，驱动前端自动生成多个变体表单。
    parsed_skus = _parse_txt_skus(lines, path.name)
    if parsed_skus:
        result.skus = parsed_skus
    fill_main_image_fields(result, document_sections, source=FieldSource.TXT, source_file=path.name)
    return fill_import_sku_colors(result)


def import_docx(path: Path, draft: ProductDraft | None = None) -> ProductDraft:
    """Word 商品简介与 TXT 共用字段和 SKU 合并规则。"""

    return import_txt(path, draft)


def apply_vision_form_data(
    draft: ProductDraft,
    form_data: dict[str, Any] | None,
    *,
    source_file: str = "vision_api",
) -> ProductDraft:
    """把视觉模型提取的 TXT 字段只填入空白草稿，并保留完整 form_data 审计。"""

    if not isinstance(form_data, dict):
        return draft
    current = dict(draft.form_data)
    for key, value in form_data.items():
        if value not in (None, "", []) and current.get(key) in (None, "", []):
            current[key] = value
    draft.form_data = current

    def fill(target: SourceField[Any], value: Any, field_name: str) -> SourceField[Any]:
        """只在目标为空时回填，已有 TXT/人工值由冲突逻辑保护。"""

        if value in (None, "", []):
            return target
        incoming = _source(value, source_file, FieldSource.VISION)
        return _merge_field(target, incoming, field_name, draft)

    def number(value: Any, *, integer: bool = False) -> int | float | None:
        """仅接受完整的纯数字字符串，避免把带单位或货币文本误写入模板数值列。"""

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

    product_name = form_data.get("product_name") or form_data.get("title")
    draft.title = fill(draft.title, product_name, "title")
    draft.listing.english_title = fill(draft.listing.english_title, product_name, "listing.english_title")
    draft.core_keyword = fill(draft.core_keyword, form_data.get("core_keyword"), "core_keyword")
    draft.listing.search_terms = fill(draft.listing.search_terms, form_data.get("core_keyword"), "listing.search_terms")
    draft.listing.description = fill(draft.listing.description, form_data.get("description"), "listing.description")
    parsed_dimensions = _dimension_values(form_data.get("product_dimensions"))
    if parsed_dimensions:
        for field_name, value in zip(("product_length", "product_width", "product_height"), parsed_dimensions):
            current_field = getattr(draft, field_name)
            setattr(draft, field_name, fill(current_field, value, field_name))
    fill_component_colors(draft, form_data.get("component_colors"))
    fill_main_image_fields(draft, form_data, source=FieldSource.VISION, source_file=source_file)
    selling_points = form_data.get("selling_points")
    if isinstance(selling_points, list):
        for index, value in enumerate(selling_points[:5]):
            if value in (None, ""):
                continue
            draft.listing.bullet_points[index] = fill(
                draft.listing.bullet_points[index], value, f"listing.bullet_points.{index}"
            )
    if draft.skus:
        sku = draft.skus[0]
        sku.sku = fill(sku.sku, form_data.get("sku"), "skus.0.sku")
        sku.price = fill(sku.price, number(form_data.get("price")), "skus.0.price")
        sku.stock = fill(sku.stock, number(form_data.get("inventory"), integer=True), "skus.0.stock")
    return draft


def import_json(path: Path, draft: ProductDraft | None = None) -> ProductDraft:
    """只读取商品事实白名单，未知列不进入领域模型。"""

    result = draft or ProductDraft()
    raw = json.loads(path.read_text(encoding="utf-8-sig"))
    facts = {key: value for key, value in raw.items() if key in _FACT_FIELDS}
    dimension_fields = {"product_length", "product_width", "product_height"}
    if any(name in facts and facts[name] not in (None, "") for name in dimension_fields):
        unit = str(facts.get("dimension_unit") or "").strip().lower()
        if unit not in {"mm", "cm"}:
            raise ValueError("DIMENSION_UNIT_REQUIRED: 商品尺寸必须明确声明 dimension_unit 为 mm 或 cm")
        if unit == "cm":
            for name in dimension_fields:
                if name in facts and facts[name] not in (None, ""):
                    facts[name] = float(facts[name]) * 10
    product_dimensions = facts.pop("product_dimensions", None)
    if product_dimensions not in (None, ""):
        parsed = _dimension_values(product_dimensions)
        if parsed:
            for field_name, value in zip(("product_length", "product_width", "product_height"), parsed):
                facts.setdefault(field_name, value)
    template_fields = {"product_name", "main_image_title", "main_image_subtitle", "material"}
    for field_name in _FACT_FIELDS - {"skus", "dimension_unit", "product_dimensions", "component_colors", "colors"} - template_fields:
        if field_name in facts:
            current = getattr(result, field_name)
            incoming = _source(facts[field_name], path.name, FieldSource.STRUCTURED_FILE)
            setattr(result, field_name, _merge_field(current, incoming, field_name, result))
    fill_component_colors(result, facts.get("component_colors", facts.get("colors")))
    fill_main_image_fields(result, facts, source=FieldSource.STRUCTURED_FILE, source_file=path.name)
    if isinstance(facts.get("skus"), list) and facts["skus"]:
        skus: list[SkuDraft] = []
        for item in facts["skus"]:
            if not isinstance(item, dict):
                continue
            sku = SkuDraft()
            for name in ("sku", "sku_spec_name", "spec_1", "spec_2", "spec_3", "spec_image", "price", "stock", "image"):
                if name in item:
                    setattr(sku, name, _source(item[name], path.name, FieldSource.STRUCTURED_FILE))
            if "upload_sku_image" in item:
                if not isinstance(item["upload_sku_image"], bool):
                    raise ValueError("SKU_IMAGE_UPLOAD_FLAG_INVALID: upload_sku_image 必须为布尔值")
                sku.upload_sku_image = item["upload_sku_image"]
            skus.append(_normalize_import_sku(sku, path.name))
        if skus:
            result.skus = skus
    return fill_import_sku_colors(result)


class _ArchiveMember(Protocol):
    filename: str
    file_size: int
    compress_size: int

    def is_dir(self) -> bool: ...

    def is_symlink(self) -> bool: ...


def _safe_member(member: _ArchiveMember, limits: ImportLimits, archive_kind: str) -> PurePosixPath:
    normalized = member.filename.replace("\\", "/")
    path = PurePosixPath(normalized)
    if path.is_absolute() or ".." in path.parts or re.match(r"^[A-Za-z]:", normalized):
        raise ValueError(f"{archive_kind}_PATH_TRAVERSAL: {member.filename}")
    if isinstance(member, zipfile.ZipInfo):
        is_symlink = stat.S_ISLNK(member.external_attr >> 16)
    else:
        is_symlink = member.is_symlink()
    if is_symlink:
        raise ValueError(f"{archive_kind}_SYMLINK_FORBIDDEN: {member.filename}")
    suffix = path.suffix.lower()
    if suffix in _EXECUTABLE_SUFFIXES:
        raise ValueError(f"{archive_kind}_EXECUTABLE_FORBIDDEN: {member.filename}")
    if suffix in _NESTED_ARCHIVES:
        raise ValueError(f"{archive_kind}_NESTED_ARCHIVE_FORBIDDEN: {member.filename}")
    if member.compress_size and member.file_size / member.compress_size > limits.max_compression_ratio:
        raise ValueError(f"{archive_kind}_COMPRESSION_RATIO_EXCEEDED: {member.filename}")
    return path


def _asset(path: Path, role: AssetRole, position: int = 0) -> InputAsset:
    with Image.open(path) as image:
        image.verify()
    with Image.open(path) as image:
        width, height = image.size
        mime = Image.MIME.get(image.format or "") or mimetypes.guess_type(path.name)[0] or "application/octet-stream"
    return InputAsset(
        role=role,
        path=str(path.resolve()),
        filename=path.name,
        mime_type=mime,
        width=width,
        height=height,
        sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
        position=position,
    )


def _extract_archive(archive_path: Path, destination: Path, rules: ImportLimits) -> None:
    """以同一套路径、类型和解压上限安全提取 ZIP/RAR。"""

    archive_kind = archive_path.suffix.lstrip(".").upper()
    if archive_kind not in {"ZIP", "RAR"}:
        raise ValueError("IMPORT_TYPE_UNSUPPORTED")
    if archive_path.stat().st_size > rules.max_zip_bytes:
        raise ValueError(f"{archive_kind}_FILE_TOO_LARGE")
    destination.mkdir(parents=True, exist_ok=False)
    archive_class = zipfile.ZipFile if archive_kind == "ZIP" else rarfile.RarFile
    try:
        archive_context = archive_class(archive_path)
    except rarfile.Error as exc:
        raise ValueError(f"RAR_OPEN_FAILED: {exc}") from exc
    with archive_context as archive:
        members = [member for member in archive.infolist() if not member.is_dir()]
        safe_members = [(_safe_member(member, rules, archive_kind), member) for member in members]
        if sum(member.file_size for _, member in safe_members) > rules.max_uncompressed_bytes:
            raise ValueError(f"{archive_kind}_UNCOMPRESSED_SIZE_EXCEEDED")
        image_count = sum(path.suffix.lower() in rules.allowed_image_suffixes for path, _ in safe_members)
        if image_count > rules.max_images:
            raise ValueError(f"{archive_kind}_IMAGE_COUNT_EXCEEDED")
        for relative, member in safe_members:
            target = destination.joinpath(*relative.parts)
            target.parent.mkdir(parents=True, exist_ok=True)
            try:
                source: BinaryIO = archive.open(member)
                with source, target.open("wb") as output:
                    shutil.copyfileobj(source, output)
            except rarfile.RarCannotExec as exc:
                raise ValueError("RAR_BACKEND_UNAVAILABLE: install unrar or unrar-free") from exc


def import_archive(archive_path: Path, destination: Path, limits: ImportLimits | None = None) -> ProductDraft:
    """将一个 ZIP 或 RAR 严格隔离为一个商品草稿。"""

    rules = limits or ImportLimits()
    _extract_archive(archive_path, destination, rules)

    draft = ProductDraft()
    text_files = sorted(path for path in destination.rglob("*") if path.is_file() and path.suffix.lower() in {".txt", ".docx"})
    # 所有 TXT 按稳定路径顺序合并，不能只取第一个文件；每个文件仍保留来源审计。
    for text_path in text_files:
        draft = import_txt(text_path, draft)
    # 保留所有原始 TXT 的字段和文件边界，避免后一个文件覆盖独立尺寸等事实。
    draft.listing.raw_text = merge_txt_context(text_files)
    if len(text_files) > 1:
        draft.conflicts.append("multiple_txt_files_merged")
    json_files = sorted(destination.rglob("*.json"))
    for json_path in json_files:
        draft = import_json(json_path, draft)
    image_paths = sorted(
        path for path in destination.rglob("*") if path.is_file() and path.suffix.lower() in rules.allowed_image_suffixes
    )
    for index, image_path in enumerate(image_paths):
        draft.assets.append(_asset(image_path, AssetRole.MAIN if index == 0 else AssetRole.OTHER, index))
    return draft


def import_zip(zip_path: Path, destination: Path, limits: ImportLimits | None = None) -> ProductDraft:
    """兼容旧调用入口；ZIP 与 RAR 统一走安全归档导入。"""

    return import_archive(zip_path, destination, limits)


def import_loose_files(paths: list[Path]) -> ProductDraft:
    """把同次上传的散装资料合并为一个商品，后续视觉阶段再确认主体一致性。"""

    draft = ProductDraft()
    text_files = sorted(path for path in paths if path.suffix.lower() in {".txt", ".docx"})
    json_files = sorted(path for path in paths if path.suffix.lower() == ".json")
    image_files = sorted(
        path for path in paths if path.suffix.lower() in ImportLimits().allowed_image_suffixes
    )
    for path in text_files:
        draft = import_txt(path, draft)
    # 导入审计保留完整原文，不能只留下最后一份 TXT；生图另取确认表单快照。
    draft.listing.raw_text = merge_txt_context(text_files)
    for path in json_files:
        draft = import_json(path, draft)
    for index, path in enumerate(image_files):
        draft.assets.append(_asset(path, AssetRole.MAIN if index == 0 else AssetRole.OTHER, index))
    if not text_files and not json_files and not image_files:
        raise ValueError("IMPORT_TYPE_UNSUPPORTED")
    return draft


def import_zips(zip_paths: list[Path], destination: Path, limits: ImportLimits | None = None) -> list[ProductDraft]:
    """每个 ZIP 使用独立子目录，文件与解析结果绝不跨 ZIP 匹配。"""

    if len(zip_paths) > 20:
        raise ValueError("BATCH_PRODUCT_LIMIT_EXCEEDED")
    destination.mkdir(parents=True, exist_ok=True)
    return [import_zip(path, destination / f"product-{index:03d}", limits) for index, path in enumerate(zip_paths, 1)]
