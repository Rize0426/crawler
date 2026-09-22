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


def _read_text(path: Path) -> str:
    raw = path.read_bytes()
    for encoding in ("utf-8-sig", "gb18030"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise ValueError(f"TXT_ENCODING_UNSUPPORTED: {path.name}")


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
    if len(text_files) > 1:
        draft.conflicts.append("multiple_txt_files")
    elif text_files:
        draft = import_txt(text_files[0], draft)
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
    if len(text_files) > 1:
        draft.conflicts.append("检测到多个 TXT 文件，请核对合并后的字段")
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
