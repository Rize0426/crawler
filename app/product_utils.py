"""规范化商品来源记录，并提供当前轻量排名特征。"""

from __future__ import annotations

import math
import re
from io import BytesIO
from typing import Any
from urllib.request import Request, urlopen

from PIL import Image, ImageOps

from app.models import Product

def parse_compact_count(value: Any) -> int:
    """把 4K+ 等公开紧凑计数转换为可比较的整数。"""

    text = str(value or "").upper().replace(",", "")
    match = re.search(r"([0-9]+(?:\.[0-9]+)?)\s*([万千KMB]?)", text)
    if not match:
        return 0
    multiplier = {
        "": 1, "千": 1_000, "万": 10_000,
        "K": 1_000, "M": 1_000_000, "B": 1_000_000_000,
    }
    return int(float(match.group(1)) * multiplier[match.group(2)])


def parse_price(value: Any) -> float | None:
    """从公开价格文本中提取第一个美元金额。"""

    match = re.search(r"\$\s*([0-9]+(?:,[0-9]{3})*(?:\.[0-9]+)?)", str(value or ""))
    return float(match.group(1).replace(",", "")) if match else None


def normalize_product(raw: dict[str, Any]) -> Product:
    """把 Elasticsearch、浏览器或本地 JSON 字段转换为 Product。"""

    design_extension = raw.get("designExtension") or {}
    pictures = design_extension.get("design_pictures", []) if isinstance(design_extension, dict) else []
    if not pictures:
        pictures = raw.get("image_urls") or raw.get("images") or []
    bullets = raw.get("bullet_points") or []
    return Product(
        asin=str(raw.get("id") or raw.get("asin") or ""),
        title=str(raw.get("title") or "").strip(),
        url=str(raw.get("url") or "").strip(),
        bought_text=str(raw.get("bought") or ""),
        bought_count=parse_compact_count(raw.get("bought")),
        rating=float(raw.get("rating") or 0),
        review_count=int(raw.get("commentCount") or 0),
        price_text=str(raw.get("pricing") or ""),
        price=parse_price(raw.get("pricing")),
        categories=[str(item) for item in raw.get("categories", []) if item],
        bullet_text=str(raw.get("summary") or "\n".join(str(item) for item in bullets)).strip(),
        image_urls=[str(item) for item in (pictures or []) if item] or [
            str(item) for item in raw.get("image_urls", raw.get("images", [])) if item
        ],
        scraped_at=str(raw.get("scraped_at") or ""),
        parent_asin=str(raw.get("parent_asin") or ""),
        brand=str(raw.get("brand") or ""),
        description=str(raw.get("description") or ""),
        aplus_text=str(raw.get("aplus_text") or ""),
        bsr=str(raw.get("bsr") or ""),
        availability=str(raw.get("availability") or ""),
        sponsored=bool(raw.get("sponsored")),
    )


def english_tokens(text: str) -> set[str]:
    """返回当前文本相似度计算使用的规范化英文词元。"""

    stopwords = {
        "a", "an", "and", "for", "in", "of", "or", "the", "to", "with",
        "toy", "gift", "colorful", "printed", "play",
    }
    return {token for token in re.findall(r"[a-z0-9]+", text.lower()) if len(token) > 2 and token not in stopwords}


def jaccard_similarity(left: str, right: str) -> float:
    """计算中英文规范化词元集合的 Jaccard 相似度。"""

    if re.search(r"[\u3400-\u9fff]", f"{left}{right}"):
        def tokens(value: str) -> set[str]:
            compact = re.sub(r"\s+", "", value.lower())
            cjk = set(re.findall(r"[\u3400-\u9fff]{2,}", compact))
            cjk.update(compact[index:index + 2] for index in range(max(len(compact) - 1, 0)) if re.search(r"[\u3400-\u9fff]", compact[index:index + 2]))
            return cjk | english_tokens(value)
        left_tokens, right_tokens = tokens(left), tokens(right)
    else:
        left_tokens, right_tokens = english_tokens(left), english_tokens(right)
    return len(left_tokens & right_tokens) / len(left_tokens | right_tokens) if left_tokens and right_tokens else 0.0


def image_vector(image: Image.Image) -> list[float]:
    """兼容旧调用方的统一轻量图像向量，维度和版本与公共特征服务一致。"""

    from app.vision.image_features import extract_image_features

    features = extract_image_features(image)
    hash_bits = [float((features.difference_hash >> bit) & 1) for bit in range(64)]
    return hash_bits + list(features.color_histogram) + list(features.luminance_layout)


def cosine_similarity(left: list[float], right: list[float]) -> float:
    """计算两个图片特征向量的余弦相似度。"""

    if len(left) != len(right):
        raise ValueError(f"图片特征维度不一致: {len(left)} != {len(right)}")

    dot = sum(a * b for a, b in zip(left, right))
    left_norm = math.sqrt(sum(value * value for value in left))
    right_norm = math.sqrt(sum(value * value for value in right))
    return dot / (left_norm * right_norm) if left_norm and right_norm else 0.0


def download_image_vector(url: str, timeout: int = 20) -> list[float] | None:
    """下载一张公开图片并生成特征，单图失败不阻断整批任务。"""

    try:
        request = Request(url, headers={"User-Agent": "Mozilla/5.0", "Accept": "image/*"})
        with urlopen(request, timeout=timeout) as response:
            return image_vector(Image.open(BytesIO(response.read())))
    except Exception:
        return None


def percentile_ranks(values: list[float]) -> list[float]:
    """把单项指标转换为 0 到 1 分位排名，相同值共享平均名次。"""

    if not values:
        return []
    order = sorted(range(len(values)), key=values.__getitem__)
    ranks = [0.0] * len(values)
    denominator = max(len(values) - 1, 1)
    start = 0
    while start < len(order):
        end = start + 1
        while end < len(order) and values[order[end]] == values[order[start]]:
            end += 1
        average_rank = ((start + end - 1) / 2) / denominator
        for position in range(start, end):
            ranks[order[position]] = average_rank
        start = end
    return ranks
