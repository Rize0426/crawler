"""采集、排名、生成和导出共同使用的稳定数据结构。"""

from __future__ import annotations

from dataclasses import dataclass

@dataclass
class Product:
    """保存规范化商品公开字段和本次运行的排名特征。"""

    asin: str
    title: str
    url: str
    bought_text: str
    bought_count: int
    rating: float
    review_count: int
    price_text: str
    price: float | None
    categories: list[str]
    bullet_text: str
    image_urls: list[str]
    scraped_at: str
    parent_asin: str = ""
    brand: str = ""
    description: str = ""
    aplus_text: str = ""
    bsr: str = ""
    availability: str = ""
    sponsored: bool = False
    text_similarity: float = 0.0
    image_similarity: float | None = None
    image_similarity_max: float | None = None
    image_similarity_top_k_mean: float | None = None
    image_similarity_pair_count: int = 0
    image_similarity_feature_version: str | None = None
    image_similarity_audit: dict | None = None
    hot_score: float = 0.0
    final_score: float = 0.0
    confidence: str = "low"
