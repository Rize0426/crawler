"""从中英双语初始样例中解析已确认的英文 Listing 内容。"""

from __future__ import annotations

import re

from app.domain.contracts import ImageTextLanguage

def extract_seed_content(
    text: str,
    language: ImageTextLanguage | str = ImageTextLanguage.EN,
) -> dict[str, str]:
    """按图片文案语言提取标题、卖点、描述和检索词，并保留双语原文。"""

    def section(start: str, end: str) -> str:
        """提取两个区块标题之间的正文。"""

        match = re.search(re.escape(start) + r"\s*(.*?)\s*" + re.escape(end), text, re.S)
        return match.group(1).strip() if match else ""

    english = {
        "title": section("【Suggested Title | English】", "【五点描述｜中文】"),
        "bullets": section("【Bullet Points | English】", "【产品描述｜中文】"),
        "description": section("【Product Description | English】", "【搜索词建议｜中文】"),
        "search_terms": section("【Search Terms | English】", "【属性建议】"),
    }
    chinese = {
        "title": section("【建议标题｜中文】", "【Suggested Title | English】"),
        "bullets": section("【五点描述｜中文】", "【Bullet Points | English】"),
        "description": section("【产品描述｜中文】", "【Product Description | English】"),
        "search_terms": section("【搜索词建议｜中文】", "【Search Terms | English】"),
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
