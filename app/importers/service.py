"""确定性且不调用外部服务的商品导入器。"""

from __future__ import annotations

import hashlib
import json
import mimetypes
import re
import shutil
import stat
import zipfile
from pathlib import Path, PurePosixPath
from typing import Any

from PIL import Image
from pydantic import BaseModel, Field

from app.domain.contracts import AssetRole, FieldSource, InputAsset, ProductDraft, SourceField, SkuDraft
from app.http_client import http_json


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
    "package_length", "package_width", "package_height", "dimension_unit", "size_template_id", "skus",
}

# 商品基础信息的中英文别名；标签归一化后再匹配，兼容常见的表单导出写法。
_FIELD_ALIASES = {
    "title": ("title", "producttitle", "productname", "商品标题", "商品名称", "产品名称", "标题", "英文标题", "englishtitle", "suggestedtitle"),
    "spu": ("spu", "spu编码", "商品组编码", "商品组id", "产品组编码", "styleid","商品编号","SPU（商品组编码）"),
    "category_id": ("categoryid", "category_id", "平台类目id", "平台类目编号", "类目id", "类目编号","类目信息","平台类目 ID"),
    "brand_id": ("brandid", "brand_id", "品牌id","品牌ID：", "品牌编号", "品牌名称", "brandname", "brand"),
    "weight": ("weight", "weightkg", "重量", "商品重量", "净重", "毛重"),
    "package_dimensions": ("packagedimensions", "包装尺寸", "包裹尺寸", "包装大小", "外箱尺寸"),
    "package_length": ("packagelength", "包装长度", "长度", "长"),
    "package_width": ("packagewidth", "包装宽度", "宽度", "宽"),
    "package_height": ("packageheight", "包装高度", "高度", "高"),
    "size_template_id": ("sizetemplateid", "size_template_id", "尺码模板id", "尺码表id", "尺寸模板id"),
}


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
    """解析 100x50x20 mm/cm 等包装尺寸，并统一换算为领域契约要求的毫米。"""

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
        cleaned = _clean_number(value, minimum=minimum, maximum=maximum, integer=integer) if name in {"category_id", "brand_id", "size_template_id", "weight", "package_length", "package_width", "package_height"} else value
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
    parsed_dimensions = _dimension_values(values.get("package_dimensions") or values.get("dimensions"))
    if parsed_dimensions:
        for name, number in zip(("package_length", "package_width", "package_height"), parsed_dimensions):
            fill(name, number, minimum=0)
    for name in ("package_length", "package_width", "package_height"):
        if getattr(draft, name).value in (None, ""):
            fill(name, values.get(name), minimum=0)
    return draft


def missing_fact_fields(draft: ProductDraft) -> list[str]:
    """返回仍为空的基础事实字段，供轻量模型只做定向补全。"""

    # 尺码模板 ID 是可选字段，缺失时不应触发网络补全请求。
    fields = {
        "spu": draft.spu.value,
        "category_id": draft.category_id.value,
        "brand_id": draft.brand_id.value,
        "weight": draft.weight.value,
        "package_length": draft.package_length.value,
        "package_width": draft.package_width.value,
        "package_height": draft.package_height.value,
    }
    return [name for name, value in fields.items() if value in (None, "")]


def complete_missing_fields(
    draft: ProductDraft,
    text: str,
    config: dict[str, str] | None = None,
    *,
    source_file: str = "light_model",
) -> tuple[ProductDraft, dict[str, Any]]:
    """仅针对缺失字段调用轻量模型，失败时保留本地解析结果并返回审计信息。"""

    local_values: dict[str, Any] = {}
    for raw_line in str(text or "").splitlines():
        match = re.match(r"^([^:：]{1,60})\s*[:：]\s*(.+)$", raw_line.strip())
        if not match:
            continue
        field_name = _alias_field(match.group(1))
        if field_name:
            local_values[field_name] = match.group(2).strip()
    apply_fact_fields(draft, local_values, source_file=source_file, source=FieldSource.TXT)
    missing = missing_fact_fields(draft)
    audit: dict[str, Any] = {
        "requested_fields": missing,
        "model": None,
        "called": False,
        "ok": not missing,
    }
    if not missing:
        return draft, audit
    settings = config or {}
    base_url = (settings.get("AIHUB_BASE_URL") or settings.get("AIHUB_IMAGE_BASE_URL") or "").rstrip("/")
    api_key = settings.get("AIHUB_API_KEY") or settings.get("AIHUB_IMAGE_API_KEY") or ""
    model = settings.get("AIHUB_LIGHT_TEXT_MODEL", "gpt-4o-mini").strip()
    if not base_url or not api_key or not model:
        audit["reason"] = "light_model_not_configured"
        return draft, audit
    prompt = (
        "只从以下商品资料中抽取指定字段，不要猜测；只返回 JSON 对象，键名必须来自字段列表。"
        f"字段列表：{json.dumps(missing, ensure_ascii=False)}\n商品资料：\n{text}"
    )
    audit.update({"model": model, "called": True})
    try:
        response = http_json(
            f"{base_url}/chat/completions",
            payload={
                "model": model,
                "messages": [
                    {"role": "system", "content": "Return one JSON object only."},
                    {"role": "user", "content": prompt},
                ],
                "temperature": 0,
                "max_tokens": 300,
            },
            api_key=api_key,
            timeout=1,
            retries=0,
        )
        content = response.get("choices", [{}])[0].get("message", {}).get("content", "")
        match = re.search(r"\{.*\}", str(content), re.S)
        values = json.loads(match.group(0)) if match else {}
        apply_fact_fields(draft, values, source_file=source_file, source=FieldSource.LLM)
        audit["ok"] = not missing_fact_fields(draft)
        audit["remaining_fields"] = missing_fact_fields(draft)
    except Exception as error:
        audit.update({"ok": False, "error": str(error)[:300], "remaining_fields": missing_fact_fields(draft)})
    return draft, audit


def _read_text(path: Path) -> str:
    raw = path.read_bytes()
    for encoding in ("utf-8-sig", "gb18030"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise ValueError(f"TXT_ENCODING_UNSUPPORTED: {path.name}")


def merge_txt_context(paths: list[Path]) -> str:
    """按稳定顺序合并多个 TXT，保留文件边界供视觉解析和审计使用。"""

    sections: list[str] = []
    for path in sorted(paths):
        sections.append(f"===== {path.name} =====\n{_read_text(path).strip()}")
    return "\n\n".join(section for section in sections if section.strip())


def import_content_sha256(path: Path) -> str:
    """计算导入文件或散装文件组的稳定摘要，用于批次内重复上传判断。"""

    files = [path] if path.is_file() else sorted(item for item in path.iterdir() if item.is_file())
    digest = hashlib.sha256()
    fingerprints = [
        item.suffix.lower().encode("ascii", errors="ignore") + hashlib.sha256(item.read_bytes()).digest()
        for item in files
    ]
    for fingerprint in sorted(fingerprints):
        digest.update(fingerprint)
    return digest.hexdigest()


def _source(value: Any, source_file: str, source: FieldSource = FieldSource.TXT) -> SourceField[Any]:
    return SourceField(value=value, source=source, source_file=source_file, confidence=1.0, confirmed=source != FieldSource.TXT)


def _merge_field(current: SourceField[Any], incoming: SourceField[Any], field_name: str, draft: ProductDraft) -> SourceField[Any]:
    """只填空值；已有人工值或不同非空值时记录冲突。"""

    if current.value in (None, ""):
        return incoming
    if incoming.value not in (None, "") and current.value != incoming.value:
        draft.conflicts.append(field_name)
        current.warnings.append(f"导入值与当前值冲突: {incoming.value}")
    return current


def import_txt(path: Path, draft: ProductDraft | None = None) -> ProductDraft:
    """解析现有中英文区块和“标题 + 1-5 五点”简化格式。"""

    result = draft or ProductDraft()
    text = _read_text(path)
    lines = [line.strip() for line in text.splitlines()]
    # 先解析显式键值事实；标题/卖点仍由下方兼容解析器处理。
    fact_values: dict[str, Any] = {}
    for raw_line in lines:
        match = re.match(r"^([^:：]{1,60})\s*[:：]\s*(.+)$", raw_line)
        if not match:
            continue
        field_name = _alias_field(match.group(1))
        if field_name:
            fact_values[field_name] = match.group(2).strip()
    apply_fact_fields(result, fact_values, source_file=path.name, source=FieldSource.TXT)
    title: str | None = None
    bullets: dict[int, str] = {}
    title_patterns = [
        re.compile(r"^(?:Suggested Title(?:\s*\|\s*English)?|English Title|标题|英文标题)\s*[:：]\s*(.+)$", re.I),
        re.compile(r"^Title\s*[:：]\s*(.+)$", re.I),
    ]
    bullet_pattern = re.compile(r"^(?:Bullet\s*)?([1-5])\s*[.、:：)]\s*(.+)$", re.I)
    for number, line in enumerate(lines, start=1):
        if not line:
            continue
        if title is None:
            for pattern in title_patterns:
                match = pattern.match(line)
                if match:
                    title = match.group(1).strip()
                    result.listing.source_lines["english_title"] = [number]
                    break
        match = bullet_pattern.match(line)
        if match:
            bullets[int(match.group(1))] = match.group(2).strip()
            result.listing.source_lines[f"bullet_{match.group(1)}"] = [number]

    result.listing.raw_text = text
    if title:
        incoming = _source(title, path.name)
        result.listing.english_title = _merge_field(result.listing.english_title, incoming, "listing.english_title", result)
        result.title = _merge_field(result.title, incoming, "title", result)
    for index, value in bullets.items():
        current = result.listing.bullet_points[index - 1]
        result.listing.bullet_points[index - 1] = _merge_field(
            current, _source(value, path.name), f"listing.bullet_points.{index - 1}", result
        )
    # 只在基础标题字段仍为空时回填别名解析出的标题，避免覆盖人工值。
    title_value = fact_values.get("title")
    if title_value and result.title.value in (None, ""):
        incoming = _source(str(title_value).strip(), path.name)
        result.title = _merge_field(result.title, incoming, "title", result)
        result.listing.english_title = _merge_field(result.listing.english_title, incoming, "listing.english_title", result)
    return result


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
        if value not in (None, "", []):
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
    dimension_fields = {"package_length", "package_width", "package_height"}
    if any(name in facts and facts[name] not in (None, "") for name in dimension_fields):
        unit = str(facts.get("dimension_unit") or "").strip().lower()
        if unit not in {"mm", "cm"}:
            raise ValueError("DIMENSION_UNIT_REQUIRED: 包装尺寸必须明确声明 dimension_unit 为 mm 或 cm")
        if unit == "cm":
            for name in dimension_fields:
                if name in facts and facts[name] not in (None, ""):
                    facts[name] = float(facts[name]) * 10
    for field_name in _FACT_FIELDS - {"skus", "dimension_unit"}:
        if field_name in facts:
            current = getattr(result, field_name)
            incoming = _source(facts[field_name], path.name, FieldSource.STRUCTURED_FILE)
            setattr(result, field_name, _merge_field(current, incoming, field_name, result))
    if isinstance(facts.get("skus"), list) and facts["skus"]:
        skus: list[SkuDraft] = []
        for item in facts["skus"]:
            if not isinstance(item, dict):
                continue
            sku = SkuDraft()
            for name in ("sku", "spec_1", "spec_2", "spec_3", "spec_image", "price", "stock", "image"):
                if name in item:
                    setattr(sku, name, _source(item[name], path.name, FieldSource.STRUCTURED_FILE))
            skus.append(sku)
        if skus:
            result.skus = skus
    return result


def _safe_member(member: zipfile.ZipInfo, limits: ImportLimits) -> PurePosixPath:
    normalized = member.filename.replace("\\", "/")
    path = PurePosixPath(normalized)
    if path.is_absolute() or ".." in path.parts or re.match(r"^[A-Za-z]:", normalized):
        raise ValueError(f"ZIP_PATH_TRAVERSAL: {member.filename}")
    mode = member.external_attr >> 16
    if stat.S_ISLNK(mode):
        raise ValueError(f"ZIP_SYMLINK_FORBIDDEN: {member.filename}")
    suffix = path.suffix.lower()
    if suffix in _EXECUTABLE_SUFFIXES:
        raise ValueError(f"ZIP_EXECUTABLE_FORBIDDEN: {member.filename}")
    if suffix in _NESTED_ARCHIVES:
        raise ValueError(f"ZIP_NESTED_ARCHIVE_FORBIDDEN: {member.filename}")
    if member.compress_size and member.file_size / member.compress_size > limits.max_compression_ratio:
        raise ValueError(f"ZIP_COMPRESSION_RATIO_EXCEEDED: {member.filename}")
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


def import_zip(zip_path: Path, destination: Path, limits: ImportLimits | None = None) -> ProductDraft:
    """将一个 ZIP 严格隔离为一个商品草稿。"""

    rules = limits or ImportLimits()
    if zip_path.stat().st_size > rules.max_zip_bytes:
        raise ValueError("ZIP_FILE_TOO_LARGE")
    destination.mkdir(parents=True, exist_ok=False)
    with zipfile.ZipFile(zip_path) as archive:
        members = [member for member in archive.infolist() if not member.is_dir()]
        safe_members = [(_safe_member(member, rules), member) for member in members]
        if sum(member.file_size for _, member in safe_members) > rules.max_uncompressed_bytes:
            raise ValueError("ZIP_UNCOMPRESSED_SIZE_EXCEEDED")
        image_count = sum(path.suffix.lower() in rules.allowed_image_suffixes for path, _ in safe_members)
        if image_count > rules.max_images:
            raise ValueError("ZIP_IMAGE_COUNT_EXCEEDED")
        for relative, member in safe_members:
            target = destination.joinpath(*relative.parts)
            target.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(member) as source, target.open("wb") as output:
                shutil.copyfileobj(source, output)

    draft = ProductDraft()
    text_files = sorted(destination.rglob("*.txt"))
    # 所有 TXT 按稳定路径顺序合并，不能只取第一个文件；每个文件仍保留来源审计。
    for text_path in text_files:
        draft = import_txt(text_path, draft)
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


def import_loose_files(paths: list[Path]) -> ProductDraft:
    """把同次上传的散装资料合并为一个商品，后续视觉阶段再确认主体一致性。"""

    draft = ProductDraft()
    text_files = sorted(path for path in paths if path.suffix.lower() == ".txt")
    json_files = sorted(path for path in paths if path.suffix.lower() == ".json")
    image_files = sorted(
        path for path in paths if path.suffix.lower() in ImportLimits().allowed_image_suffixes
    )
    for path in text_files:
        draft = import_txt(path, draft)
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
