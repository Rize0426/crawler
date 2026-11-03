"""验证共享候选资格规则兼容抓取记录与规范化商品快照。"""

from __future__ import annotations

import unittest
from dataclasses import asdict

from app.models import Product
from app.domain.contracts import ImageTextLanguage
from app.vision.candidate_retrieval import RetrievalIntent, candidate_is_eligible, reference_search_queries


class CandidateRetrievalTests(unittest.TestCase):
    """确保相关性和硬排除都能读取两种商品字段结构中的 bullet 文本。"""

    def test_browser_budget_reserves_short_core_and_distinct_synonym(self):
        self.assertEqual(reference_search_queries(
            ["3D printed waiter tray service bell moving tray concept", "Waiter Tray Bell Concept"],
            core_phrase="waiter figurine",
            alternate_queries=["Waiter Figurine", "  server figurine  "],
        ), ["waiter figurine", "server figurine"])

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

    def test_chinese_compound_query_is_split_into_meaningful_two_character_tokens(self) -> None:
        """中文长复合词不能要求整串连续出现，否则淘宝正常候选会被全部清空。"""

        intent = RetrievalIntent(
            core_queries=("黄色四足科幻炮塔模型",),
            language=ImageTextLanguage.ZH_CN,
        )
        candidate = {"id": "TURRET", "title": "科幻防御炮塔模型摆件"}

        self.assertTrue(candidate_is_eligible(candidate, intent))

    def test_search_discovery_fallback_never_overrides_hard_exclusion(self) -> None:
        """搜索前排可进入语义复核，但数字素材等硬排除仍必须优先生效。"""

        intent = RetrievalIntent(
            core_queries=("黄色四足科幻炮塔模型",),
            hard_exclusions=("数字素材",),
            language=ImageTextLanguage.ZH_CN,
        )
        candidate = {
            "id": "DIGITAL", "title": "不相关数字素材",
            "discoveries": [{"query": "黄色四足科幻炮塔模型", "position": 1}],
        }

        self.assertFalse(candidate_is_eligible(
            candidate, intent, allow_discovery_fallback=True,
        ))


if __name__ == "__main__":
    unittest.main()
