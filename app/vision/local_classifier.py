"""本地图片分类器。只做图片质量、主体和规格图分类，不生成商品事实字段。"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from PIL import Image, ImageFilter, ImageStat


CLASSIFIER_VERSION = "local-rules-v4"
_DIMENSION_PHRASES = (
    "尺寸图", "尺寸表", "尺码表", "尺寸标注", "尺寸参数", "测量图", "测量表",
)
_DIMENSION_ENGLISH_PATTERN = re.compile(
    r"\b(?:dimensions|measurement|measurements|size\s+chart|size\s+table|dimension\s+chart)\b",
    re.I,
)
_DIMENSION_VALUE_PATTERN = re.compile(
    r"\d+(?:[.,]\d+)?\s*(?:(?:mm|cm|in|inch|inches)(?![a-z])|毫米|厘米|英寸)",
    re.I,
)
_MARKETING_SIZE_PATTERN = re.compile(r"(?:超大|特大|大)尺寸|\blarge\s+size\b|\boversized\b", re.I)
_MAIN_FILENAME_PATTERN = re.compile(
    r"(?:^|[\s_-])main(?:[\s_-]+image)?(?:$|[\s_-])|主图(?!案)",
    re.I,
)
_DETAIL_TERMS = ("细节", "特写", "detail", "closeup", "close-up", "macro")
_PACKAGE_TERMS = ("包装", "说明书", "package", "packaging", "manual", "instruction")


def _name_tokens(path: Path) -> str:
    """将文件名标准化为可审计的分类文本。"""
    return re.sub(r"[\W_]+", " ", path.stem.lower(), flags=re.UNICODE).strip()


def _filename_has_dimension_hint(path: Path) -> bool:
    """仅接受明确尺寸图命名或数值尺寸组合，排除“大尺寸”等营销描述。"""

    stem = path.stem.casefold()
    searchable = re.sub(r"[_-]+", " ", stem)
    has_measurement = bool(_DIMENSION_VALUE_PATTERN.search(searchable))
    if _MARKETING_SIZE_PATTERN.search(searchable) and not has_measurement:
        return False
    return (
        any(phrase in searchable for phrase in _DIMENSION_PHRASES)
        and "尺寸图案" not in searchable
        or bool(_DIMENSION_ENGLISH_PATTERN.search(searchable))
        or has_measurement
    )


def _sku_labels_from_filename(path: Path, sku_candidates: list[str] | None) -> list[str]:
    """仅在文件名明确包含候选 SKU 编码时返回标签，避免猜测未知 SKU。"""

    candidates = list(dict.fromkeys(
        str(candidate).strip() for candidate in (sku_candidates or []) if str(candidate).strip()
    ))
    stem = path.stem.casefold()
    matches: list[tuple[int, int, str]] = []
    for candidate in candidates:
        pattern = re.compile(
            rf"(?<![0-9a-z]){re.escape(candidate.casefold())}(?![0-9a-z])"
        )
        match = pattern.search(stem)
        if match:
            matches.append((match.start(), match.end(), candidate))
    # 候选编码存在前缀关系时只保留文件名中更长的完整编码。
    return [
        label for start, end, label in matches
        if not any(
            other_start <= start and end <= other_end and (other_end - other_start) > (end - start)
            for other_start, other_end, _ in matches
        )
    ]


def _edge_ratio(image: Image.Image) -> float:
    """用边缘像素比例估计图片是否主要展示结构或细节。"""
    gray = image.convert("L").resize((96, 96))
    edges = gray.filter(ImageFilter.FIND_EDGES)
    values = list(edges.getdata())
    return sum(value >= 48 for value in values) / max(len(values), 1)


def classify_image(path: Path, sku_candidates: list[str] | None = None) -> dict[str, Any]:
    """为单张图片输出主体、尺寸图和角色分类。"""
    tokens = _name_tokens(path)
    with Image.open(path) as source:
        image = source.convert("RGB")
        width, height = image.size
        stat = ImageStat.Stat(image.resize((32, 32)))
        brightness = sum(stat.mean) / 3 / 255
        edge_ratio = _edge_ratio(image)
    dimension_hint = _filename_has_dimension_hint(path)
    package_hint = any(term in tokens for term in _PACKAGE_TERMS)
    detail_hint = any(term in tokens for term in _DETAIL_TERMS)
    main_role_hint = bool(_MAIN_FILENAME_PATTERN.search(path.stem.casefold()))
    white_background = brightness >= 0.84 and edge_ratio <= 0.34
    is_subject = not package_hint
    if dimension_hint:
        role = "spec_1_image"
    elif detail_hint or edge_ratio >= 0.42:
        role = "detail"
    elif main_role_hint:
        role = "main"
    else:
        role = "other"
    confidence = 0.9 if dimension_hint or package_hint else (0.85 if main_role_hint else 0.55)
    return {
        "file": str(path.resolve()),
        "width": width,
        "height": height,
        "aspect_ratio": round(width / height, 4) if height else None,
        "role": role,
        "category": {
            "main": "main_image", "spec_1_image": "spec_1_image", "detail": "detail_images",
        }.get(role, "other"),
        "sku_labels": _sku_labels_from_filename(path, sku_candidates),
        "is_subject": is_subject,
        "is_dimension_image": dimension_hint,
        "confidence": confidence,
        "source": "local_rules",
        "classifier_version": CLASSIFIER_VERSION,
        "signals": {
            "filename_dimension_hint": dimension_hint,
            "filename_package_hint": package_hint,
            "filename_detail_hint": detail_hint,
            "filename_main_role_hint": main_role_hint,
            "white_background_hint": white_background,
            "edge_ratio": round(edge_ratio, 4),
        },
    }


def classify_images(paths: list[Path], sku_candidates: list[str] | None = None) -> dict[str, Any]:
    """串行分类图片并返回可写入导入审计的结果。"""
    results: list[dict[str, Any]] = []
    warnings: list[str] = []
    for path in paths:
        try:
            results.append(classify_image(path, sku_candidates))
        except Exception as error:
            warnings.append(f"图片分类失败：{path.name}: {str(error)[:200]}")
            results.append({
                "file": str(path.resolve()),
                "role": "other",
                "category": "other",
                "sku_labels": _sku_labels_from_filename(path, sku_candidates),
                "is_subject": None,
                "is_dimension_image": False,
                "confidence": 0.0,
                "source": "local_rules",
                "error": "IMAGE_CLASSIFICATION_FAILED",
            })
    subject_results = [item for item in results if item.get("is_subject") is True]
    same_subject = bool(subject_results) and len(subject_results) == len(results)
    if len(results) > 1:
        warnings.append("同主体判断仅依据本地图片规则，复杂多主体图片需要人工确认")
    if any(item.get("confidence", 0) < 0.6 for item in results):
        warnings.append("存在低置信度图片分类，禁止自动提交外部表单")
    groups = [list(range(1, len(results) + 1))] if same_subject else []
    return {
        "available": True,
        "provider": "local_rules",
        "model": CLASSIFIER_VERSION,
        "same_subject": same_subject if results else None,
        "confidence": min((float(item.get("confidence", 0)) for item in results), default=0.0),
        "groups": groups,
        "images": results,
        "warnings": warnings,
        "requires_review": bool(warnings) or any(item.get("confidence", 0) < 0.8 for item in results),
    }


def select_local_references(paths: list[Path], count: int = 3) -> list[int]:
    """按角色优先级串行选择互补图片，返回 1 开始的序号。"""
    if not paths:
        raise ValueError("没有可选择的参考图")
    count = min(max(int(count), 1), len(paths))
    priority = {"main": 0, "spec_1_image": 1, "detail": 2, "other": 3}
    classified = [(index, classify_image(path)) for index, path in enumerate(paths, 1)]
    classified.sort(key=lambda item: priority.get(item[1]["role"], 9))
    selected: list[int] = []
    seen_roles: set[str] = set()
    for index, item in classified:
        if item["role"] not in seen_roles or len(selected) < count:
            selected.append(index)
            seen_roles.add(item["role"])
        if len(selected) == count:
            break
    return selected
