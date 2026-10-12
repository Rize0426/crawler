"""Amazon 商品图片 URL 规范化规则。"""

from __future__ import annotations

import re


def original_image_url(url: str) -> str:
    """移除 Amazon 缩略图尺寸修饰符，优先请求原始分辨率图片。"""

    return re.sub(r"\._[^./]+_\.(?=[A-Za-z0-9]+(?:\?|$))", ".", str(url).strip())
