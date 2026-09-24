"""验证共享候选资格规则兼容抓取记录与规范化商品快照。"""

from __future__ import annotations

import unittest
from dataclasses import asdict

from app.models import Product
from app.vision.candidate_retrieval import RetrievalIntent, candidate_is_eligible


class CandidateRetrievalTests(unittest.TestCase):
    """确保相关性和硬排除都能读取两种商品字段结构中的 bullet 文本。"""

    def test_serialized_product_bullet_text_affects_relevance_and_exclusion(self) -> None:
        """规范化 Product 的 bullet_text 必须参与相关性与硬排除判断。"""

        intent = RetrievalIntent(
            core_queries=("ceramic coffee mug",),
            hard_exclusions=("weapon",),
        )
        relevant = asdict(Product(
            asin="MUG-1", title="Studio drinkware", url="", bought_text="",
            bought_count=0, rating=0.0, review_count=0, price_text="", price=None,
            categories=[], bullet_text="Ceramic coffee mug with a glazed finish",
            image_urls=[], scraped_at="",
        ))
        excluded = asdict(Product(
            asin="MUG-2", title="Ceramic coffee mug", url="", bought_text="",
            bought_count=0, rating=0.0, review_count=0, price_text="", price=None,
            categories=[], bullet_text="Replica weapon design for display",
            image_urls=[], scraped_at="",
        ))

        self.assertTrue(candidate_is_eligible(relevant, intent))
        self.assertFalse(candidate_is_eligible(excluded, intent))

    def test_scraper_bullet_points_affect_relevance_and_exclusion(self) -> None:
        """原始抓取结构的 bullet_points 列表继续作为候选判断证据。"""

        intent = RetrievalIntent(
            core_queries=("ceramic coffee mug",),
            hard_exclusions=("weapon",),
        )
        relevant = {
            "id": "MUG-3", "title": "Studio drinkware",
            "bullet_points": ["Ceramic coffee mug with a glazed finish"],
        }
        excluded = {
            "id": "MUG-4", "title": "Ceramic coffee mug",
            "bullet_points": ["Replica weapon design for display"],
        }

        self.assertTrue(candidate_is_eligible(relevant, intent))
        self.assertFalse(candidate_is_eligible(excluded, intent))


if __name__ == "__main__":
    unittest.main()
