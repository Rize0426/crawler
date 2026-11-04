"""商品简介的确定性区块解析，正文只添加标签和列表格式。"""

from __future__ import annotations

import re


_NUMBERED_HEADING = re.compile(r"^(?:[一二三四五六七八九十百]+[、.．]|\d+[、.．)]|[（(][一二三四五六七八九十百\d]+[）)])\s*")
_SECTION_NAMES = {
    "产品名称": "product_name", "商品名称": "product_name", "商品标题": "product_name",
    "产品尺寸": "dimension_details", "商品尺寸": "dimension_details",
    "打印配置": "print_configuration",
    "设计灵感": "design_inspiration", "特点细节": "feature_details", "功能": "function",
}
_METADATA_LABEL = re.compile(
    r"^(?:商品\s*id|spu(?:编码)?|(?:商品)?sku(?:编码|编号|价格|库存|规格名称)?|规格[123](?:名称)?|价格|库存)$", re.I,
)


def document_label(value: str) -> str:
    return _NUMBERED_HEADING.sub("", value.strip()).strip()


def _heading(line: str) -> tuple[str, str] | None:
    parts = re.split(r"[:：]", document_label(line), maxsplit=1)
    label, value = parts if len(parts) == 2 else (parts[0], "")
    normalized = re.sub(r"\s+", "", label)
    section = _SECTION_NAMES.get(normalized)
    if section:
        return section, value.strip()
    if _METADATA_LABEL.fullmatch(normalized) or re.match(r"^[一二三四五六七八九十百]+[、.．]", line.strip()):
        return "", ""
    return None


def without_print_configuration(text: str) -> str:
    """打印参数不进入字段提取和视觉上下文。"""

    output: list[str] = []
    skipping = False
    for line in text.splitlines():
        heading = _heading(line)
        if heading is not None:
            skipping = heading[0] == "print_configuration"
        if not skipping:
            output.append(line)
    return "\n".join(output)


def parse_product_sections(text: str) -> dict[str, str]:
    sections: dict[str, list[str]] = {}
    current = ""
    for raw_line in text.splitlines():
        line = raw_line.strip()
        heading = _heading(line)
        if heading is not None:
            current, value = heading
            if current and current != "print_configuration":
                sections.setdefault(current, [])
                if value:
                    sections[current].append(value)
            continue
        if current and current != "print_configuration" and line:
            sections[current].append(line)
    return {key: "\n".join(value) for key, value in sections.items()}


def format_product_attributes(sections: dict[str, str]) -> str:
    blocks: list[str] = []
    for field, label in (
        ("design_inspiration", "设计灵感"), ("feature_details", "特点细节"), ("function", "功能"),
    ):
        lines = [re.sub(r"^[-*•·]\s*", "", line.strip()) for line in sections.get(field, "").splitlines()]
        if any(lines):
            blocks.append(f"{label}：\n" + "\n".join(f"- {line}" for line in lines if line))
    return "\n".join(blocks)


def overall_dimensions(details: str) -> tuple[float, float, float] | None:
    """只取明确整体尺寸，逐轴换算单位，不拼接或推算部件尺寸。"""

    axis = r"(\d+(?:\.\d+)?)\s*(mm|cm|毫米|厘米)?"
    dimensions = re.compile(axis + r"\s*[xX×*]\s*" + axis + r"\s*[xX×*]\s*" + axis, re.I)
    for line in details.splitlines():
        label = document_label(line)
        if not re.match(r"^(?:整体|合盖|成品|外部|外形|整机)[^:：]*[:：]", label):
            continue
        name, value = re.split(r"[:：]", label, maxsplit=1)
        if re.search(r"内腔|内部|壁厚|包装|外箱", name):
            continue
        match = dimensions.search(value)
        if not match:
            continue
        parts = match.groups()
        shared_unit = next((parts[index].lower() for index in (5, 3, 1) if parts[index]), "")
        if not shared_unit:
            continue
        return tuple(
            float(parts[index]) * (10 if (parts[index + 1] or shared_unit).lower() in {"cm", "厘米"} else 1)
            for index in (0, 2, 4)
        )
    return None
