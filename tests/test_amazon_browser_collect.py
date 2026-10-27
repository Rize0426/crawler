"""验证 Amazon 浏览器采集的请求预算与本轮审计口径。"""

from __future__ import annotations

import unittest
from unittest.mock import MagicMock, patch

from app.product_sources.amazon import collector as amazon_collector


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
    def test_http_error_response_stops_search_and_is_audited(self) -> None:
        manager, page = _playwright_mock()
        page.goto.return_value.status = 503

        with (
            patch.object(amazon_collector, "sync_playwright", return_value=manager),
            patch.object(amazon_collector, "find_chrome", return_value=None),
            patch.object(amazon_collector.time, "sleep"),
            patch.object(amazon_collector, "parse_search_page") as parse,
        ):
            products, audit = amazon_collector.collect_amazon(
                queries=["query", "second"], pages=1, details=0,
                headed=False, save_html=False, delay_ms=0,
            )

        self.assertEqual(products, [])
        self.assertEqual(audit["stop_reason"], "upstream_http_error")
        self.assertEqual(audit["page_audits"][0]["http_status"], 503)
        self.assertEqual(page.goto.call_count, 1)
        parse.assert_not_called()

    def test_detail_snapshot_targets_product_gallery_and_description_images(self) -> None:
        """详情图片选择范围限定在当前商品图库与 A+ 内容。"""

        page = MagicMock()
        amazon_collector.detail_snapshot(page)
        script = page.evaluate.call_args.args[0]

        self.assertIn("#landingImage", script)
        self.assertIn("data-a-dynamic-image", script)
        self.assertIn("#altImages img", script)
        self.assertIn("#aplus img", script)
        self.assertIn("#productDescription_feature_div img", script)
        self.assertNotIn("document.querySelectorAll('img')", script)

    def test_lazy_detail_loader_scrolls_in_bounded_steps(self) -> None:
        page = MagicMock()

        amazon_collector._load_amazon_detail_content(page)

        self.assertEqual(page.mouse.wheel.call_count, 8)
        self.assertEqual(page.wait_for_timeout.call_args_list[0].args, (600,))
        self.assertEqual(page.goto.call_count, 0)

    def test_enrichment_loads_lazy_images_and_preserves_search_card_image(self) -> None:
        page = MagicMock()
        page.url = "https://www.amazon.com/dp/ASIN000001"
        page.title.return_value = "Product"
        product = _product(1)
        product["designExtension"] = {"design_pictures": ["https://images.example/card.jpg"]}
        product["summary"] = "Product summary"
        product["pricing"] = "$10"
        product["bought"] = ""
        data = {
            "title": "Product", "byline": "Brand", "bullets": [], "description": "",
            "aplus": "", "price": "$10", "rating": "4.5 out of 5 stars", "reviews": "12",
            "bought": "", "availability": "In stock", "categories": [],
            "variants": [], "images": ["https://images.example/gallery.jpg"],
            "detailsText": "", "directBsr": "", "attributes": [], "html": "",
        }
        with (
            patch.object(amazon_collector, "_load_amazon_detail_content") as load_content,
            patch.object(amazon_collector, "detail_snapshot", return_value=data),
        ):
            succeeded = amazon_collector.enrich_detail(page, product, [], None)

        self.assertTrue(succeeded)
        load_content.assert_called_once_with(page)
        self.assertEqual(product["designExtension"]["design_pictures"], [
            "https://images.example/card.jpg", "https://images.example/gallery.jpg",
        ])

    def test_captcha_page_skips_lazy_image_loading(self) -> None:
        page = MagicMock()
        page.url = "https://www.amazon.com/errors/validateCaptcha"
        page.title.return_value = "Amazon CAPTCHA"
        issues: list[dict] = []

        with patch.object(amazon_collector, "_load_amazon_detail_content") as load_content:
            succeeded = amazon_collector.enrich_detail(page, _product(1), issues, None)

        self.assertFalse(succeeded)
        self.assertEqual(issues[0]["issue"], "captcha_or_robot_page")
        load_content.assert_not_called()

    def test_detail_audit_only_counts_current_navigation_and_caps_it_at_ten(self) -> None:
        products = [_product(index, detail_status="success") for index in range(12)]
        manager, _ = _playwright_mock()

        with (
            patch.object(amazon_collector, "sync_playwright", return_value=manager),
            patch.object(amazon_collector, "find_chrome", return_value=None),
            patch.object(amazon_collector.time, "sleep"),
            patch.object(
                amazon_collector,
                "enrich_detail",
                side_effect=[True] * 4 + [False] * 6,
            ) as enrich,
        ):
            _, audit = amazon_collector.collect_amazon(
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
            patch.object(amazon_collector, "sync_playwright", return_value=manager),
            patch.object(amazon_collector, "find_chrome", return_value=None),
            patch.object(amazon_collector.time, "sleep"),
            patch.object(
                amazon_collector,
                "enrich_detail",
                side_effect=lambda _page, product, _issues, _snapshots: bool(product.get("url")),
            ),
        ):
            _, audit = amazon_collector.collect_amazon(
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
            patch.object(amazon_collector, "sync_playwright", return_value=manager),
            patch.object(amazon_collector, "find_chrome", return_value=None),
            patch.object(amazon_collector.time, "sleep"),
            patch.object(
                amazon_collector,
                "parse_search_page",
                side_effect=[first_page, second_page],
            ) as parse,
        ):
            products, audit = amazon_collector.collect_amazon(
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
            patch.object(amazon_collector, "sync_playwright", return_value=manager),
            patch.object(amazon_collector, "find_chrome", return_value=None),
            patch.object(amazon_collector.time, "sleep"),
            patch.object(amazon_collector, "parse_search_page", return_value=repeated_page),
        ):
            products, audit = amazon_collector.collect_amazon(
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

    def test_filtered_search_does_not_stop_at_ten_unusable_raw_results(self) -> None:
        first_page = [_product(index) for index in range(10)]
        second_page = [_product(index) for index in range(10, 20)]
        for item in second_page:
            item["image_urls"] = ["https://example.test/image.jpg"]
        manager, _ = _playwright_mock()
        with (
            patch.object(amazon_collector, "sync_playwright", return_value=manager),
            patch.object(amazon_collector, "find_chrome", return_value=None),
            patch.object(amazon_collector.time, "sleep"),
            patch.object(amazon_collector, "parse_search_page", side_effect=[first_page, second_page]) as parse,
        ):
            products, audit = amazon_collector.collect_amazon(
                queries=["first", "second"], pages=1, details=0,
                headed=False, save_html=False, delay_ms=0,
                candidate_filter=lambda item: int(item["id"][4:]) >= 10,
            )
        self.assertEqual(parse.call_count, 2)
        self.assertEqual(len(products), 20)
        self.assertEqual(audit["stop_reason"], "candidate_limit_reached")

    def test_two_failed_navigations_stop_search_and_recreate_failed_page(self) -> None:
        manager, page = _playwright_mock()
        context = manager.__enter__.return_value.chromium.launch.return_value.new_context.return_value
        replacement = MagicMock()
        page.goto.side_effect = RuntimeError("ERR_CONNECTION_CLOSED")
        replacement.goto.side_effect = RuntimeError("ERR_CONNECTION_CLOSED")
        context.new_page.side_effect = [page, replacement]
        with (
            patch.object(amazon_collector, "sync_playwright", return_value=manager),
            patch.object(amazon_collector, "find_chrome", return_value=None),
            patch.object(amazon_collector.time, "sleep"),
        ):
            products, audit = amazon_collector.collect_amazon(
                queries=["first", "second"], pages=2, details=0,
                headed=False, save_html=False, delay_ms=0,
            )
        self.assertEqual(products, [])
        self.assertEqual(audit["attempted_page_count"], 2)
        self.assertEqual(audit["stop_reason"], "consecutive_navigation_failures")
        page.close.assert_called_once()
        self.assertEqual(len(audit["page_audits"]), 2)

    def test_first_navigation_failure_does_not_discard_successful_next_query(self) -> None:
        manager, page = _playwright_mock()
        context = manager.__enter__.return_value.chromium.launch.return_value.new_context.return_value
        replacement = MagicMock()
        replacement.url = "https://www.amazon.com/s?k=second"
        replacement.title.return_value = "Amazon"
        page.goto.side_effect = RuntimeError("ERR_CONNECTION_CLOSED")
        context.new_page.side_effect = [page, replacement]
        with (
            patch.object(amazon_collector, "sync_playwright", return_value=manager),
            patch.object(amazon_collector, "find_chrome", return_value=None),
            patch.object(amazon_collector.time, "sleep"),
            patch.object(amazon_collector, "parse_search_page", return_value=[_product(index) for index in range(5)]),
        ):
            products, audit = amazon_collector.collect_amazon(
                queries=["first", "second"], pages=1, details=0,
                headed=False, save_html=False, delay_ms=0,
            )
        self.assertEqual(len(products), 5)
        self.assertEqual(audit["attempted_page_count"], 2)
        self.assertEqual(audit["stop_reason"], "search_completed")


if __name__ == "__main__":
    unittest.main()
