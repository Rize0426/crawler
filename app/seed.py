"""从中英双语初始样例中解析已确认的英文 Listing 内容。"""

from __future__ import annotations

from app.domain.contracts import ImageTextLanguage
from app.importers.listing import extract_bullet_lines, parse_listing_text

def extract_seed_content(
    text: str,
    language: ImageTextLanguage | str = ImageTextLanguage.EN,
) -> dict[str, str]:
    """按图片文案语言提取标题、卖点、描述和检索词，并保留双语原文。"""

    # 上传层与流水线共用同一解析器，避免新旧 TXT 格式在不同阶段得到不同结果。
    parsed = parse_listing_text(text)
    english = {
        "title": str(parsed.get("title_en") or "").strip(),
        "bullets": "\n".join(
            f"{index}. {value}" for index, value in enumerate(
                extract_bullet_lines(str(parsed.get("bullets_en") or "")), 1
            )
        ),
        "description": str(parsed.get("description_en") or "").strip(),
        "search_terms": str(parsed.get("search_terms_en") or "").strip(),
    }
    chinese = {
        "title": str(parsed.get("title_zh") or "").strip(),
        "bullets": "\n".join(
            f"{index}. {value}" for index, value in enumerate(
                extract_bullet_lines(str(parsed.get("bullets_zh") or "")), 1
            )
        ),
        "description": str(parsed.get("description_zh") or "").strip(),
        "search_terms": str(parsed.get("search_terms_zh") or "").strip(),
    }
    language = ImageTextLanguage(language)
    selected = chinese if language == ImageTextLanguage.ZH_CN else english
    return {
        **selected,
        "title_en": english["title"], "bullets_en": english["bullets"],
        "description_en": english["description"], "search_terms_en": english["search_terms"],
        "title_zh": chinese["title"], "bullets_zh": chinese["bullets"],
        "description_zh": chinese["description"], "search_terms_zh": chinese["search_terms"],
    }
