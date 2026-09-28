"""验证 Amazon 浏览器采集的请求预算与本轮审计口径。"""

from __future__ import annotations

import unittest
from unittest.mock import MagicMock, patch

import amazon_browser_collect


def _product(index: int, *, url: bool = True, detail_status: str = "not_attempted") -> dict:
    """构造不依赖真实网页的最小商品记录。"""

    return {
        "id": f"ASIN{index:06d}",
        "title": f"Product {index}",
        "url": f"https://www.amazon.com/dp/ASIN{index:06d}" if url else "",
        "detail_status": detail_status,
        "discoveries": [{"query": "query", "page": 1, "position": index + 1}],
        "sponsored": False,
    }


def _playwright_mock(*, page_url: str = "https://www.amazon.com/s?k=query", title: str = "Amazon"):
    """建立只记录调用、不访问网络的 Playwright 替身。"""

    search_page = MagicMock()
    search_page.url = page_url
    search_page.title.return_value = title
    detail_page = MagicMock()

    context = MagicMock()
    context.new_page.side_effect = [search_page, detail_page]
    browser = MagicMock()
    browser.new_context.return_value = context
    playwright = MagicMock()
    playwright.chromium.launch.return_value = browser
    manager = MagicMock()
    manager.__enter__.return_value = playwright
    manager.__exit__.return_value = False
    return manager, search_page


class AmazonBrowserCollectBudgetTests(unittest.TestCase):
    def test_detail_audit_only_counts_current_navigation_and_caps_it_at_ten(self) -> None:
        products = [_product(index, detail_status="success") for index in range(12)]
        manager, _ = _playwright_mock()

        with (
            patch.object(amazon_browser_collect, "sync_playwright", return_value=manager),
            patch.object(amazon_browser_collect, "find_chrome", return_value=None),
            patch.object(amazon_browser_collect.time, "sleep"),
            patch.object(
                amazon_browser_collect,
                "enrich_detail",
                side_effect=[True] * 4 + [False] * 6,
            ) as enrich,
        ):
            _, audit = amazon_browser_collect.collect_amazon(
                queries=[],
                pages=1,
                details=20,
                headed=False,
                save_html=False,
                delay_ms=0,
                products=products,
            )

        self.assertEqual(enrich.call_count, 10)
        self.assertEqual([call.args[1]["id"] for call in enrich.call_args_list], [item["id"] for item in products[:10]])
        self.assertEqual(audit["detail_requested"], 20)
        self.assertEqual(audit["detail_planned"], 10)
        self.assertEqual(audit["detail_attempted"], 10)
        self.assertEqual(audit["detail_succeeded"], 4)
        self.assertEqual(audit["completeness"]["population"], "detail_attempted")
        self.assertEqual(audit["completeness"]["records"], 10)
        self.assertEqual(audit["stop_reason"], "detail_only")

    def test_detail_planned_can_exceed_actual_navigation_when_url_is_missing(self) -> None:
        products = [
            _product(1, url=False, detail_status="success"),
            _product(2, url=False, detail_status="success"),
            _product(3, url=False, detail_status="success"),
        ]
        manager, _ = _playwright_mock()

        with (
            patch.object(amazon_browser_collect, "sync_playwright", return_value=manager),
            patch.object(amazon_browser_collect, "find_chrome", return_value=None),
            patch.object(amazon_browser_collect.time, "sleep"),
            patch.object(
                amazon_browser_collect,
                "enrich_detail",
                side_effect=lambda _page, product, _issues, _snapshots: bool(product.get("url")),
            ),
        ):
            _, audit = amazon_browser_collect.collect_amazon(
                queries=[],
                pages=1,
                details=3,
                headed=False,
                save_html=False,
                delay_ms=0,
                products=products,
            )

        self.assertEqual(audit["detail_requested"], 3)
        self.assertEqual(audit["detail_planned"], 3)
        self.assertEqual(audit["detail_attempted"], 0)
        self.assertEqual(audit["detail_succeeded"], 0)
        self.assertEqual(audit["completeness"]["population"], "detail_attempted")
        self.assertEqual(audit["completeness"]["records"], 0)

    def test_search_keeps_first_five_per_page_and_stops_at_ten_unique_products(self) -> None:
        first_page = [_product(index) for index in range(8)]
        second_page = [_product(index) for index in range(10, 18)]
        manager, search_page = _playwright_mock()

        with (
            patch.object(amazon_browser_collect, "sync_playwright", return_value=manager),
            patch.object(amazon_browser_collect, "find_chrome", return_value=None),
            patch.object(amazon_browser_collect.time, "sleep"),
            patch.object(
                amazon_browser_collect,
                "parse_search_page",
                side_effect=[first_page, second_page],
            ) as parse,
        ):
            products, audit = amazon_browser_collect.collect_amazon(
                queries=["query", "second query", "third query"],
                pages=3,
                details=0,
                headed=False,
                save_html=False,
                delay_ms=0,
            )

        self.assertEqual(parse.call_count, 2)
        self.assertEqual(search_page.goto.call_count, 2)
        self.assertEqual(
            [item["id"] for item in products],
            [item["id"] for item in first_page[:5] + second_page[:5]],
        )
        self.assertEqual(audit["requested_page_count"], 9)
        self.assertEqual(audit["attempted_page_count"], 2)
        self.assertEqual(audit["search_products"], 10)
        self.assertEqual(audit["search_results_per_page"], 5)
        self.assertEqual(audit["stop_reason"], "candidate_limit_reached")

    def test_search_reports_page_budget_stop(self) -> None:
        repeated_page = [_product(index) for index in range(5)]
        manager, search_page = _playwright_mock()

        with (
            patch.object(amazon_browser_collect, "sync_playwright", return_value=manager),
            patch.object(amazon_browser_collect, "find_chrome", return_value=None),
            patch.object(amazon_browser_collect.time, "sleep"),
            patch.object(amazon_browser_collect, "parse_search_page", return_value=repeated_page),
        ):
            products, audit = amazon_browser_collect.collect_amazon(
                queries=["query", "second query"],
                pages=3,
                details=0,
                headed=False,
                save_html=False,
                delay_ms=0,
            )

        self.assertEqual(len(products), 5)
        self.assertEqual(search_page.goto.call_count, 5)
        self.assertEqual(audit["requested_page_count"], 6)
        self.assertEqual(audit["attempted_page_count"], 5)
        self.assertEqual(audit["stop_reason"], "search_page_limit_reached")


if __name__ == "__main__":
    unittest.main()
