"""导入层 Listing 文案解析。

本模块只负责识别 TXT 中的标题、五点、详情描述和搜索词区块，
不负责调用翻译或文案生成服务。把标签识别集中在导入层，能够让
上传导入、视觉兜底和旧流水线使用同一套边界规则。
"""

from __future__ import annotations

import re
from typing import Any


_SECTION_FIELDS = ("title", "bullets", "description", "search_terms")
_LANGUAGES = ("en", "zh")


def _empty_sections() -> dict[str, Any]:
    """创建稳定的解析结果结构，避免调用方重复判断键是否存在。"""

    return {
        **{f"{field}_{language}": "" for field in _SECTION_FIELDS for language in _LANGUAGES},
        "is_listing": False,
        "is_asset_guide": False,
    }


def _normalize_label(value: str) -> str:
    """归一化中英文标签，兼容全角标点、斜杠和括号变体。"""

    text = str(value or "").strip().lower()
    text = (
        text.replace("｜", "|")
        .replace("：", ":")
        .replace("（", "(")
        .replace("）", ")")
        .replace("【", "[")
        .replace("】", "]")
    )
    return re.sub(r"[\s_\-:|/\\(),.、\[\]{}<>]+", "", text)


def _header_info(label: str) -> tuple[str, str | None, bool] | None:
    """返回区块字段、显式语言和是否明确标注语言。"""

    normalized = _normalize_label(label)
    if not normalized:
        return None

    # 先匹配带语言的具体标签，避免“English title”被通用 title 规则吞掉。
    if (
        "suggestedtitleenglish" in normalized
        or "englishtitlesuggested" in normalized
        or normalized in {"englishtitle", "titleenglish", "英文标题"}
    ):
        return "title", "en", True
    if (
        "建议标题" in normalized
        or "中文标题" in normalized
        or normalized in {"标题中文", "chinesetitle"}
    ):
        return "title", "zh", True

    if (
        "bulletpointsenglish" in normalized
        or "keybulletsenglish" in normalized
        or normalized in {"englishbullets", "englishkeybullets"}
    ):
        return "bullets", "en", True
    if "五点描述中文" in normalized or "中文五点" in normalized:
        return "bullets", "zh", True
    if "五点描述" in normalized or "keybullets" in normalized or "bulletpoints" in normalized:
        return "bullets", None, False

    if (
        "productdescriptionenglish" in normalized
        or normalized in {"englishdescription", "descriptionenglish"}
    ):
        return "description", "en", True
    if "产品描述中文" in normalized or "详情描述中文" in normalized:
        return "description", "zh", True
    if "详情描述" in normalized or "产品描述" in normalized or "productdescription" in normalized:
        return "description", None, False

    if (
        "searchtermsenglish" in normalized
        or normalized in {"englishsearchterms", "searchtermsen"}
    ):
        return "search_terms", "en", True
    if "搜索词建议中文" in normalized or "中文搜索词" in normalized:
        return "search_terms", "zh", True
    if "搜索词" in normalized or "searchterms" in normalized:
        return "search_terms", None, False

    return None


def _split_header(line: str) -> tuple[str, str] | None:
    """从一行中拆出标签和同行值；无冒号的完整标签也可识别。"""

    stripped = line.strip()
    if not stripped:
        return None
    match = re.match(r"^(.{1,140}?)[：:]\s*(.*)$", stripped)
    if match and _header_info(match.group(1)):
        return match.group(1).strip(), match.group(2).strip()
    unwrapped = stripped
    if unwrapped.startswith("[") and unwrapped.endswith("]"):
        unwrapped = unwrapped[1:-1].strip()
    # 无冒号时只接受完整且稳定的标签；不能把正文句子如
    # “English product description”误判为新标题。
    standalone_labels = {
        "suggestedtitleenglish", "englishtitlesuggested", "englishtitle","English title (suggested)", "titleenglish", "英文标题",
        "中文标题建议", "建议标题", "chinesetitle", "标题中文","中文标题（建议）",
        "bulletpointsenglish", "keybulletsenglish", "englishbullets",
        "englishkeybullets", "五点描述", "五点描述中文", "中文五点","五点描述 / Key bullets",
        "keybullets", "bulletpoints", "五点卖点", "productdescriptionenglish",
        "englishdescription", "descriptionenglish", "详情描述", "产品描述","详情描述 / Product description",
        "产品描述中文", "详情描述中文", "productdescription", "searchtermsenglish",
        "englishsearchterms", "searchtermsen", "搜索词", "搜索词建议",
        "搜索词建议中文", "中文搜索词", "searchterms","搜索词建议 / Search terms",
    }
    if _normalize_label(unwrapped) in standalone_labels and _header_info(unwrapped):
        return unwrapped, ""
    return None


def _contains_cjk(value: str) -> bool:
    return bool(re.search(r"[\u3400-\u9fff]", value or ""))


def looks_like_english(value: Any) -> bool:
    """判断值是否可作为英文栏位，不让中文源文本静默进入英文字段。"""

    text = str(value or "").strip()
    return bool(re.search(r"[A-Za-z]", text)) and not _contains_cjk(text)


def _infer_language(value: str) -> str | None:
    """为没有明确语言后缀的混合标签按正文内容推断语言。"""

    text = str(value or "").strip()
    if not text:
        return None
    cjk_count = len(re.findall(r"[\u3400-\u9fff]", text))
    latin_count = len(re.findall(r"[A-Za-z]", text))
    if cjk_count and (cjk_count >= 2 or not latin_count):
        return "zh"
    if latin_count:
        return "en"
    return None


def _is_non_listing_heading(line: str) -> bool:
    """识别资产说明/合规说明的标题，防止其正文被并入搜索词或五点。"""

    # 合规标题经常直接带正文（“合规提示：...”），只比较冒号左侧标签。
    heading = re.split(r"[：:]", line, maxsplit=1)[0].strip()
    normalized = _normalize_label(heading)
    return normalized in {
        "合规提示", "compliance", "amazonlistingassetguide", "imageordersuggestion",
        "属性建议", "attributes", "图片资产说明", "图片顺序建议", "交付文件",
        "deliverablemodelfiles", "readmeassembly",
    } or normalized.startswith("deliverable")


def is_asset_guide_text(text: str, *, filename: str = "") -> bool:
    """判断 TXT 是否明显是图片资产说明，而不是 Listing 文案来源。"""

    haystack = f"{filename}\n{text}".lower()
    markers = (
        "asset guide", "image order suggestion", "deliverable model files",
        "amazon_01_main", "amazon_02_", "amazon_03_", "图片资产", "图片顺序",
    )
    return any(marker in haystack for marker in markers)


def extract_bullet_lines(value: str) -> list[str]:
    """提取五点区块正文，去掉 1-5 的展示序号但保留其他文本。"""

    values: list[str] = []
    for raw_line in str(value or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        match = re.match(r"^(?:bullet\s*)?([1-5])\s*[.、:：)]\s*(.+)$", line, re.I)
        values.append((match.group(2) if match else line).strip())
    return [item for item in values if item]


def _append_section(result: dict[str, Any], field: str, language: str, value: str) -> None:
    """写入区块并避免同一来源重复追加。"""

    key = f"{field}_{language}"
    value = value.strip()
    if not value:
        return
    current = str(result.get(key) or "").strip()
    if not current:
        result[key] = value
    elif value not in current:
        result[key] = f"{current}\n{value}"


def _parse_legacy_sections(text: str, result: dict[str, Any]) -> None:
    """兼容旧的“标题：... + 1-5.”格式，但跳过明显的资产说明文件。"""

    # 合并多个 TXT 时按文件边界分别判断，资产说明不能阻断旁边真正的旧 Listing。
    if result.get("is_asset_guide") and not re.search(r"^=====.*=====\s*$", str(text or ""), re.M):
        return
    segments = re.split(r"^=====.*=====\s*$", str(text or ""), flags=re.M)
    title_patterns = (
        re.compile(r"^(?:suggested\s+title(?:\s*\|\s*english)?|english\s+title|title|标题|商品标题|产品标题)\s*[:：]\s*(.+)$", re.I),
    )
    for segment in segments:
        if is_asset_guide_text(segment):
            continue
        lines = [line.strip() for line in segment.splitlines()]
        title: str | None = None
        bullets: dict[int, str] = {}
        # 仅出现“listing”字样不足以证明裸数字是五点，必须有标题或卖点语境。
        listing_context = bool(re.search(r"五点|卖点|bullet|商品标题|产品标题", segment, re.I))
        for line in lines:
            if not line:
                continue
            if title is None:
                for pattern in title_patterns:
                    match = pattern.match(line)
                    if match:
                        title = match.group(1).strip()
                        listing_context = True
                        break
            match = re.match(r"^(?:bullet\s*)?([1-5])\s*[.、:：)]\s*(.+)$", line, re.I)
            if match:
                bullets[int(match.group(1))] = match.group(2).strip()
        if title:
            language = _infer_language(title) or "en"
            _append_section(result, "title", language, title)
        if listing_context and bullets:
            values = [bullets[index] for index in sorted(bullets)]
            language = _infer_language("\n".join(values)) or "en"
            _append_section(result, "bullets", language, "\n".join(values))
        result["is_listing"] = bool(result.get("is_listing") or title or (listing_context and bullets))


def parse_listing_text(text: str, *, filename: str = "") -> dict[str, Any]:
    """解析旧/新 TXT 格式并返回中英文区块及来源判定。"""

    result = _empty_sections()
    result["is_asset_guide"] = is_asset_guide_text(text, filename=filename)
    current: tuple[str, str | None, list[str], bool] | None = None

    def finish() -> None:
        """结束当前区块，根据显式标签或正文推断语言后写入结果。"""

        nonlocal current
        if current is None:
            return
        field, explicit_language, lines, explicit = current
        value = "\n".join(lines).strip()
        if field == "bullets":
            value = "\n".join(extract_bullet_lines(value))
        if value:
            language = explicit_language or _infer_language(value)
            # 标签语言可能写错；正文校验优先，防止中文显式 English 区块污染英文栏位。
            if explicit_language == "en" and not looks_like_english(value):
                language = "zh"
            elif explicit_language == "zh" and looks_like_english(value):
                language = "en"
            if language in _LANGUAGES:
                _append_section(result, field, language, value)
                result["is_listing"] = True
        current = None

    for raw_line in str(text or "").splitlines():
        line = raw_line.strip()
        # merge_txt_context 的文件边界不能成为上一个区块的正文。
        if line.startswith("=====") and line.endswith("====="):
            finish()
            continue
        header = _split_header(line)
        if header:
            label, inline_value = header
            info = _header_info(label)
            if info:
                finish()
                field, language, explicit = info
                current = (field, language, [inline_value] if inline_value else [], explicit)
                continue
        if current and _is_non_listing_heading(line):
            finish()
            continue
        if current is not None:
            current[2].append(line)
    finish()

    _parse_legacy_sections(text, result)
    return result
