"""商品候选检索、相关性过滤与记录去重。"""

from __future__ import annotations

import re
from typing import Any

from app.domain.contracts import ImageTextLanguage
from app.http_client import http_json
from app.product_sources.contracts import TOP_PRODUCT_COUNT
from app.vision.candidate_retrieval import query_tokens

MIN_TOP_COUNT = TOP_PRODUCT_COUNT
MIN_BROWSER_CANDIDATES = 5
PHRASE_STOPWORDS = {
    "a", "an", "and", "for", "of", "the", "with", "new", "colorful",
    "printed", "printable", "custom", "handmade",
}
DIGITAL_MARKERS = {
    "digital download", "digital file", "instant download", "stl file", "stl files",
    "3d model file", "printable file", "svg file", "pdf download",
}

def extract_core_phrase(
    title: str,
    language: ImageTextLanguage | str = ImageTextLanguage.EN,
) -> str:
    """从标题第一个分句中保守提取商品品类核心短语。"""

    language = ImageTextLanguage(language)
    clause = re.split(r"[,|;：\-]", title, maxsplit=1)[0]
    if language == ImageTextLanguage.ZH_CN:
        cjk = re.findall(r"[\u3400-\u9fff]{2,}", clause)
        if cjk:
            return " ".join(cjk[:3])
        latin = re.findall(r"[A-Za-z0-9]+", clause)
        if latin:
            return " ".join(latin[:4]).lower()
        raise ValueError("Cannot derive a Chinese product phrase from the configured title")
    tokens = [
        token.lower()
        for token in re.findall(r"[A-Za-z0-9]+", clause)
        if token.lower() not in PHRASE_STOPWORDS
    ]
    if len(tokens) >= 3:
        # Amazon titles commonly start with a brand or collection name.
        tokens = tokens[-2:]
    if not tokens:
        raise ValueError("Cannot derive an English product phrase from Suggested Title")
    return " ".join(tokens)

def build_search_queries(
    core_phrase: str,
    seed_title: str,
    language: ImageTextLanguage | str = ImageTextLanguage.EN,
) -> list[str]:
    """根据核心短语和标题动态生成浏览器检索词，不写死商品类型。"""

    language = ImageTextLanguage(language)
    if language == ImageTextLanguage.ZH_CN:
        clauses = [part.strip() for part in re.split(r"[,，|;；：:]", seed_title) if part.strip()]
        queries = [core_phrase, *clauses[:2]]
        return list(dict.fromkeys(query for query in queries if query))[:4]
    queries = [core_phrase]
    core_tokens = set(re.findall(r"[a-z0-9]+", core_phrase.lower()))
    for clause in re.split(r"[,|;:]", seed_title)[1:]:
        qualifiers = [
            token.lower()
            for token in re.findall(r"[A-Za-z0-9]+", clause)
            if token.lower() not in PHRASE_STOPWORDS and token.lower() not in core_tokens
        ]
        if qualifiers:
            queries.append(f"{core_phrase} {' '.join(qualifiers[:3])}")
    return list(dict.fromkeys(query for query in queries if "best seller" not in query.lower()))[:4]

def is_digital_product(text: str) -> bool:
    """判断文本是否表示数字下载、模型文件等非实体商品。"""

    lowered = text.lower()
    return any(marker in lowered for marker in DIGITAL_MARKERS)

def strict_relevance(
    raw: dict[str, Any],
    core_phrase: str,
    *,
    seed_is_digital: bool = False,
    language: ImageTextLanguage | str = ImageTextLanguage.EN,
) -> bool:
    """要求包含全部品类词元，并排除与实体样例不符的数字商品。"""

    language = ImageTextLanguage(language)
    searchable = " ".join(
        [
            str(raw.get("title") or ""),
            str(raw.get("summary") or ""),
            " ".join(str(value) for value in raw.get("categories", []) if value),
        ]
    ).lower().replace("-", " ")
    if language == ImageTextLanguage.ZH_CN:
        normalized_searchable = re.sub(r"\s+", "", searchable)
        required_cjk = query_tokens(core_phrase, language)
        if required_cjk and not all(token in normalized_searchable for token in required_cjk):
            return False
        return seed_is_digital or not is_digital_product(searchable)
    # 连字符在 Amazon 标题中可能写作 sci-fi、sci fi 或 scifi，统一后再比较。
    required = re.findall(r"[a-z0-9]+", core_phrase.lower().replace("-", " "))
    if not required or not all(re.search(rf"\b{re.escape(token)}\b", searchable) for token in required):
        return False
    return seed_is_digital or not is_digital_product(searchable)

def build_es_query(core_phrase: str, size: int = 250) -> dict[str, Any]:
    """构建针对标题、摘要、类目和商品信息的 Elasticsearch 查询。"""

    return {
        "size": size,
        "query": {
            "multi_match": {
                "query": core_phrase,
                "fields": ["title^5", "summary^2", "categories", "product_information"],
                "operator": "and",
            }
        },
    }

def fetch_es_candidates(es_url: str, core_phrase: str) -> list[dict[str, Any]]:
    """从内网 Elasticsearch 获取候选，连接失败时返回空列表触发回退。"""

    try:
        response = http_json(
            f"{es_url.rstrip('/')}/_search",
            payload=build_es_query(core_phrase),
            timeout=3,
            retries=0,
        )
        return [hit.get("_source", {}) for hit in response.get("hits", {}).get("hits", [])]
    except Exception as error:
        print(f"[*] 内网 ES ({es_url}) 无法连通或超时: {error}，自动切换至本机爬虫数据源")
        return []

def canonical_key(raw: dict[str, Any]) -> str:
    """优先使用 parent ASIN 构建商品去重键。"""

    return str(raw.get("parent_asin") or raw.get("id") or raw.get("asin") or "").upper()

def record_completeness(raw: dict[str, Any]) -> int:
    """统计候选记录中已填充的关键字段数量。"""

    fields = (
        "title", "url", "summary", "bullet_points", "description", "aplus_text",
        "pricing", "rating", "commentCount", "bsr", "categories", "designExtension",
    )
    return sum(bool(raw.get(field)) for field in fields)

def dedupe_products(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """按 parent ASIN 去重，并保留字段最完整的变体记录。"""

    selected: dict[str, dict[str, Any]] = {}
    anonymous = 0
    for item in records:
        key = canonical_key(item)
        if not key:
            anonymous += 1
            key = f"ANONYMOUS-{anonymous}"
        current = selected.get(key)
        if current is None or record_completeness(item) > record_completeness(current):
            selected[key] = item
    return list(selected.values())

def needs_browser_fallback(relevant_count: int, minimum: int = MIN_TOP_COUNT) -> bool:
    """判断严格相关候选数量是否不足，需要浏览器数据源补充。"""

    return relevant_count < minimum
