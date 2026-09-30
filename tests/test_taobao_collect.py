"""离线验证淘宝采集的导航预算、提前停止与审计计数。"""

from __future__ import annotations

import tempfile
import unittest
from contextlib import contextmanager, nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from app.product_sources import ProductDetailRequest, ProductSearchRequest
from app.product_sources.taobao import TaobaoCollectionStatus, TaobaoPlaywrightAdapter


def _product(index: int, *, query: str, page: int) -> dict:
    """构造可由淘宝去重与发现记录合并逻辑消费的最小商品。"""

    return {
        "id": f"item-{index}",
        "title": f"商品 {index}",
        "url": f"https://item.taobao.com/item.htm?id={index}",
        "discoveries": [{"query": query, "page": page, "position": index + 1}],
        "designExtension": {"design_pictures": [f"https://img.example/{index}.jpg"]},
        "detail_status": "not_attempted",
    }


def _page_mock() -> MagicMock:
    """建立不访问网络、但保留导航 URL 的 Playwright 页面替身。"""

    page = MagicMock()
    page.url = "about:blank"
    page.frames = []
    page.title.return_value = "淘宝搜索"
    page.locator.return_value.inner_text.return_value = "正常商品列表"
    page.content.return_value = "<html><body>正常商品列表</body></html>"

    def navigate(url: str, **_kwargs: object) -> SimpleNamespace:
        page.url = url
        return SimpleNamespace(status=200)

    page.goto.side_effect = navigate
    return page


def _playwright_manager() -> MagicMock:
    """建立仅满足 ``sync_playwright`` 上下文协议的替身。"""

    manager = MagicMock()
    manager.__enter__.return_value = MagicMock()
    manager.__exit__.return_value = False
    return manager


def _profile_browser_context(context: MagicMock, profile_dir: Path):
    """构造会执行启动前检查、但不启动真实 Chromium 的 Profile 上下文。"""

    @contextmanager
    def open_context(_playwright: object, **kwargs: object):
        prelaunch_check = kwargs.get("prelaunch_check")
        if callable(prelaunch_check):
            prelaunch_check(profile_dir)
        yield context

    return open_context


class TaobaoCollectBudgetTests(unittest.TestCase):
    def test_canonical_detail_url_drops_search_tracking_parameters(self) -> None:
        """详情请求只保留商品 ID，并正确保留淘宝或天猫商品域名。"""

        from app.product_sources.taobao import _canonical_detail_url

        self.assertEqual(_canonical_detail_url({
            "id": "848410628971",
            "url": "https://item.taobao.com/item.htm?id=848410628971&spm=search&skuId=12",
        }), "https://item.taobao.com/item.htm?id=848410628971")
        self.assertEqual(_canonical_detail_url({
            "id": "932556994879",
            "url": "https://detail.tmall.com/item.htm?id=932556994879&xxc=taobaoSearch",
        }), "https://detail.tmall.com/item.htm?id=932556994879")

    def test_detail_extractor_does_not_scan_global_thumbnail_or_picture_nodes(self) -> None:
        """详情补图选择器不得把推荐商品缩略图当作当前 Top1 图集。"""

        page = MagicMock()
        page.evaluate.return_value = {"images": []}
        from app.product_sources.taobao import _parse_detail_page

        _parse_detail_page(page)
        script = page.evaluate.call_args.args[0]
        self.assertNotIn('[class*="thumb" i] img', script)
        self.assertNotIn('picture source', script)
        self.assertIn('#J_UlThumb img', script)
        self.assertIn('#J_DivItemDesc img', script)
        self.assertIn('[data-spm*="description"] img', script)
        self.assertIn('script[type="application/ld+json"]', script)

    def test_lazy_detail_loader_scrolls_in_bounded_steps(self) -> None:
        """详情懒图加载只滚动有限步数，不产生额外导航。"""

        page = MagicMock()
        from app.product_sources.taobao import _load_lazy_detail_content

        _load_lazy_detail_content(page)

        self.assertEqual(page.mouse.wheel.call_count, 8)
        self.assertEqual(page.wait_for_timeout.call_args_list[0].args, (600,))
        self.assertEqual(page.goto.call_count, 0)

    def test_search_uses_shallow_pages_keeps_five_and_stops_at_ten(self) -> None:
        """先横向搜索各关键词第一页，累计十条后不得继续发起导航。"""

        page = _page_mock()
        context = MagicMock()
        context.new_page.return_value = page
        manager = _playwright_manager()
        parsed_pages = [
            [_product(index, query="主关键词", page=1) for index in range(8)],
            [_product(index, query="近义词", page=1) for index in range(10, 18)],
        ]

        with (
            tempfile.TemporaryDirectory() as directory,
            patch("app.product_sources.taobao.sync_playwright", return_value=manager),
            patch("app.product_sources.taobao.taobao_browser_context", return_value=nullcontext(context)),
            patch("app.product_sources.taobao.taobao_authentication_mode", return_value="persistent_profile"),
            patch("app.product_sources.taobao._parse_search_page", side_effect=parsed_pages) as parse,
            patch("app.product_sources.taobao.time.sleep") as sleep,
        ):
            result = TaobaoPlaywrightAdapter().collect_candidates(ProductSearchRequest(
                queries=("主关键词", "近义词"),
                output_dir=Path(directory),
                pages=2,
            ))

        navigated_urls = [call.args[0] for call in page.goto.call_args_list]
        self.assertEqual(len(navigated_urls), 2)
        self.assertIn("q=%E4%B8%BB%E5%85%B3%E9%94%AE%E8%AF%8D", navigated_urls[0])
        self.assertIn("q=%E8%BF%91%E4%B9%89%E8%AF%8D", navigated_urls[1])
        self.assertTrue(all("page=1" in url for url in navigated_urls))
        self.assertEqual(parse.call_count, 2)
        self.assertEqual(
            [item["id"] for item in result.records],
            [f"item-{index}" for index in (*range(5), *range(10, 15))],
        )
        self.assertEqual(result.audit["requested_page_count"], 4)
        self.assertEqual(result.audit["attempted_page_count"], 2)
        self.assertEqual(result.audit["parsed_count"], 16)
        self.assertEqual(result.audit["considered_count"], 10)
        self.assertEqual(result.audit["per_page_candidate_limit"], 5)
        self.assertEqual(result.audit["stop_reason"], "candidate_limit_reached")
        self.assertEqual(result.audit["status"], TaobaoCollectionStatus.SUCCESS)
        sleep.assert_called_once()

    def test_access_gate_stops_all_later_navigation(self) -> None:
        """一旦发现明确门禁，后续关键词和页码都不再访问。"""

        page = _page_mock()
        page.title.side_effect = ["淘宝搜索", "安全验证"]
        page.locator.return_value.inner_text.side_effect = ["正常商品列表", "请完成验证"]
        page.content.side_effect = [
            "<html><body>正常商品列表</body></html>",
            "<html><body>请完成验证</body></html>",
        ]
        context = MagicMock()
        context.new_page.return_value = page
        manager = _playwright_manager()

        with (
            tempfile.TemporaryDirectory() as directory,
            patch("app.product_sources.taobao.sync_playwright", return_value=manager),
            patch("app.product_sources.taobao.taobao_browser_context", return_value=nullcontext(context)),
            patch("app.product_sources.taobao.taobao_authentication_mode", return_value="persistent_profile"),
            patch(
                "app.product_sources.taobao._parse_search_page",
                return_value=[_product(1, query="主关键词", page=1)],
            ) as parse,
            patch("app.product_sources.taobao.time.sleep"),
        ):
            result = TaobaoPlaywrightAdapter().collect_candidates(ProductSearchRequest(
                queries=("主关键词", "近义词"),
                output_dir=Path(directory),
                pages=2,
            ))

        self.assertEqual(page.goto.call_count, 2)
        self.assertEqual(parse.call_count, 1)
        self.assertEqual(result.audit["attempted_page_count"], 2)
        self.assertEqual(result.audit["blocked_page_count"], 1)
        self.assertEqual(result.audit["stop_reason"], "access_gate")
        self.assertEqual(result.audit["status"], TaobaoCollectionStatus.BLOCKED)

    def test_search_defaults_to_one_page_per_query(self) -> None:
        """未验证深页偏移时只访问各关键词第一页，避免重复第一页。"""

        page = _page_mock()
        context = MagicMock()
        context.new_page.return_value = page
        manager = _playwright_manager()
        parsed_pages = [
            [_product(1, query="主关键词", page=1)],
            [_product(2, query="近义词", page=1)],
        ]

        with (
            tempfile.TemporaryDirectory() as directory,
            patch.dict(
                "os.environ",
                {"TAOBAO_MAX_PAGES_PER_QUERY": "1", "TAOBAO_PAGE_OFFSET_SIZE": "0"},
                clear=False,
            ),
            patch("app.product_sources.taobao.sync_playwright", return_value=manager),
            patch("app.product_sources.taobao.taobao_browser_context", return_value=nullcontext(context)),
            patch("app.product_sources.taobao.taobao_authentication_mode", return_value="persistent_profile"),
            patch("app.product_sources.taobao._parse_search_page", side_effect=parsed_pages),
            patch("app.product_sources.taobao.time.sleep") as sleep,
        ):
            result = TaobaoPlaywrightAdapter().collect_candidates(ProductSearchRequest(
                queries=("主关键词", "近义词"), output_dir=Path(directory), pages=2,
            ))

        self.assertEqual(page.goto.call_count, 2)
        self.assertTrue(all("page=1" in call.args[0] for call in page.goto.call_args_list))
        self.assertEqual(result.audit["configured_pages_per_query"], 2)
        self.assertEqual(result.audit["effective_pages_per_query"], 1)
        self.assertEqual(result.audit["requested_page_count"], 4)
        self.assertEqual(result.audit["planned_page_count"], 2)
        self.assertEqual(result.audit["stop_reason"], "page_budget_exhausted")
        self.assertEqual(result.audit["status"], TaobaoCollectionStatus.SUCCESS)
        sleep.assert_called_once()

    def test_search_uses_explicit_offset_for_verified_second_page(self) -> None:
        """显式配置分页偏移后，第二页 URL 必须与第一页不同。"""

        page = _page_mock()
        context = MagicMock()
        context.new_page.return_value = page
        manager = _playwright_manager()
        parsed_pages = [
            [_product(1, query="主关键词", page=1)],
            [_product(2, query="主关键词", page=2)],
        ]

        with (
            tempfile.TemporaryDirectory() as directory,
            patch.dict(
                "os.environ",
                {"TAOBAO_MAX_PAGES_PER_QUERY": "2", "TAOBAO_PAGE_OFFSET_SIZE": "44"},
                clear=False,
            ),
            patch("app.product_sources.taobao.sync_playwright", return_value=manager),
            patch("app.product_sources.taobao.taobao_browser_context", return_value=nullcontext(context)),
            patch("app.product_sources.taobao.taobao_authentication_mode", return_value="persistent_profile"),
            patch("app.product_sources.taobao._parse_search_page", side_effect=parsed_pages),
            patch("app.product_sources.taobao.time.sleep") as sleep,
        ):
            result = TaobaoPlaywrightAdapter().collect_candidates(ProductSearchRequest(
                queries=("主关键词",), output_dir=Path(directory), pages=2,
            ))

        urls = [call.args[0] for call in page.goto.call_args_list]
        self.assertEqual(len(urls), 2)
        self.assertIn("page=1", urls[0])
        self.assertIn("page=2", urls[1])
        self.assertIn("s=44", urls[1])
        self.assertNotEqual(urls[0], urls[1])
        self.assertEqual(result.audit["planned_page_count"], 2)
        self.assertEqual(result.audit["attempted_page_count"], 2)
        self.assertEqual(result.audit["status"], TaobaoCollectionStatus.SUCCESS)
        sleep.assert_called_once()

    def test_search_stops_when_second_page_returns_first_page_url(self) -> None:
        """淘宝将深页归一回第一页时立即停止，不能继续累积重复请求。"""

        page = _page_mock()
        first_url = "https://s.taobao.com/search?page=1&q=test&search_type=item&tab=all"

        def normalize_to_first_page(_url: str, **_kwargs: object) -> SimpleNamespace:
            page.url = first_url
            return SimpleNamespace(status=200)

        page.goto.side_effect = normalize_to_first_page
        context = MagicMock()
        context.new_page.return_value = page
        manager = _playwright_manager()
        parsed_pages = [
            [_product(1, query="test", page=1)],
            [_product(2, query="test", page=2)],
        ]

        with (
            tempfile.TemporaryDirectory() as directory,
            patch.dict(
                "os.environ",
                {"TAOBAO_MAX_PAGES_PER_QUERY": "2", "TAOBAO_PAGE_OFFSET_SIZE": "44"},
                clear=False,
            ),
            patch("app.product_sources.taobao.sync_playwright", return_value=manager),
            patch("app.product_sources.taobao.taobao_browser_context", return_value=nullcontext(context)),
            patch("app.product_sources.taobao.taobao_authentication_mode", return_value="persistent_profile"),
            patch("app.product_sources.taobao._parse_search_page", side_effect=parsed_pages),
            patch("app.product_sources.taobao.time.sleep"),
        ):
            result = TaobaoPlaywrightAdapter().collect_candidates(ProductSearchRequest(
                queries=("test",), output_dir=Path(directory), pages=2,
            ))

        self.assertEqual(page.goto.call_count, 2)
        self.assertEqual(result.audit["stop_reason"], "pagination_duplicate_detected")
        self.assertEqual(result.audit["page_audits"][-1]["status"], "pagination_duplicate")
        self.assertEqual(result.audit["page_audits"][-1]["duplicate_reason"], "same_final_url")
        self.assertEqual(result.audit["status"], TaobaoCollectionStatus.SUCCESS)

    def test_access_gate_persists_cooldown_and_blocks_next_task(self) -> None:
        """门禁冷却写入 Profile 后，下一任务不得再启动页面导航。"""

        page = _page_mock()

        def blocked_navigation(url: str, **_kwargs: object) -> SimpleNamespace:
            page.url = url
            return SimpleNamespace(status=429)

        page.goto.side_effect = blocked_navigation
        context = MagicMock()
        context.new_page.return_value = page
        manager = _playwright_manager()

        with tempfile.TemporaryDirectory() as directory:
            profile_dir = Path(directory) / "profile"
            profile_dir.mkdir()
            risk_state = profile_dir / ".crawler-risk-state.json"
            open_context = _profile_browser_context(context, profile_dir)
            with (
                patch.dict(
                    "os.environ",
                    {
                        "TAOBAO_RISK_STATE_FILE": str(risk_state),
                        "TAOBAO_GATE_COOLDOWN_BASE_SECONDS": "60",
                        "TAOBAO_GATE_COOLDOWN_MAX_SECONDS": "120",
                        "TAOBAO_REQUEST_BUDGET_MAX": "10",
                    },
                    clear=False,
                ),
                patch("app.product_sources.taobao.sync_playwright", return_value=manager),
                patch(
                    "app.product_sources.taobao.taobao_browser_context",
                    side_effect=open_context,
                ),
                patch(
                    "app.product_sources.taobao.taobao_authentication_mode",
                    return_value="persistent_profile",
                ),
                patch("app.product_sources.taobao.time.sleep"),
            ):
                adapter = TaobaoPlaywrightAdapter()
                first = adapter.collect_candidates(ProductSearchRequest(
                    queries=("主关键词",), output_dir=Path(directory), pages=1,
                ))
                second = adapter.collect_candidates(ProductSearchRequest(
                    queries=("主关键词",), output_dir=Path(directory), pages=1,
                ))

            self.assertTrue(risk_state.is_file())

        self.assertEqual(first.audit["status"], TaobaoCollectionStatus.BLOCKED)
        self.assertEqual(first.audit["risk_guard"]["cooldown_seconds"], 60)
        self.assertEqual(second.audit["status"], TaobaoCollectionStatus.BLOCKED)
        self.assertEqual(second.audit["stop_reason"], "risk_cooldown_active")
        self.assertEqual(second.audit["attempted_page_count"], 0)
        self.assertEqual(page.goto.call_count, 1)
        self.assertEqual(context.new_page.call_count, 1)

    def test_request_budget_blocks_next_task_before_navigation(self) -> None:
        """滚动预算耗尽后，下一任务在 Chromium 启动前进入保护暂停。"""

        page = _page_mock()
        context = MagicMock()
        context.new_page.return_value = page
        manager = _playwright_manager()

        with tempfile.TemporaryDirectory() as directory:
            profile_dir = Path(directory) / "profile"
            profile_dir.mkdir()
            risk_state = profile_dir / ".crawler-risk-state.json"
            open_context = _profile_browser_context(context, profile_dir)
            with (
                patch.dict(
                    "os.environ",
                    {
                        "TAOBAO_RISK_STATE_FILE": str(risk_state),
                        "TAOBAO_REQUEST_BUDGET_MAX": "1",
                        "TAOBAO_REQUEST_BUDGET_WINDOW_SECONDS": "3600",
                        "TAOBAO_REQUEST_BUDGET_COOLDOWN_SECONDS": "60",
                    },
                    clear=False,
                ),
                patch("app.product_sources.taobao.sync_playwright", return_value=manager),
                patch(
                    "app.product_sources.taobao.taobao_browser_context",
                    side_effect=open_context,
                ),
                patch(
                    "app.product_sources.taobao.taobao_authentication_mode",
                    return_value="persistent_profile",
                ),
                patch(
                    "app.product_sources.taobao._parse_search_page",
                    return_value=[_product(1, query="主关键词", page=1)],
                ),
                patch("app.product_sources.taobao.time.sleep"),
            ):
                adapter = TaobaoPlaywrightAdapter()
                first = adapter.collect_candidates(ProductSearchRequest(
                    queries=("主关键词",), output_dir=Path(directory), pages=1,
                ))
                second = adapter.collect_candidates(ProductSearchRequest(
                    queries=("主关键词",), output_dir=Path(directory), pages=1,
                ))

        self.assertEqual(first.audit["status"], TaobaoCollectionStatus.SUCCESS)
        self.assertEqual(second.audit["status"], TaobaoCollectionStatus.BLOCKED)
        self.assertEqual(second.audit["stop_reason"], "request_budget_exhausted")
        self.assertEqual(second.audit["attempted_page_count"], 0)
        self.assertEqual(page.goto.call_count, 1)
        self.assertEqual(context.new_page.call_count, 1)

    def test_persistent_profile_enforces_delay_between_separate_tasks(self) -> None:
        """两个独立成功任务之间也必须遵守写入 Profile 的导航间隔。"""

        page = _page_mock()
        context = MagicMock()
        context.new_page.return_value = page
        manager = _playwright_manager()

        with tempfile.TemporaryDirectory() as directory:
            profile_dir = Path(directory) / "profile"
            profile_dir.mkdir()
            risk_state = profile_dir / ".crawler-risk-state.json"
            open_context = _profile_browser_context(context, profile_dir)
            with (
                patch.dict(
                    "os.environ",
                    {
                        "TAOBAO_RISK_STATE_FILE": str(risk_state),
                        "TAOBAO_REQUEST_BUDGET_MAX": "10",
                        "TAOBAO_REQUEST_DELAY_MIN_MS": "7000",
                        "TAOBAO_REQUEST_DELAY_MAX_MS": "7000",
                    },
                    clear=False,
                ),
                patch("app.product_sources.taobao.sync_playwright", return_value=manager),
                patch(
                    "app.product_sources.taobao.taobao_browser_context",
                    side_effect=open_context,
                ),
                patch(
                    "app.product_sources.taobao.taobao_authentication_mode",
                    return_value="persistent_profile",
                ),
                patch(
                    "app.product_sources.taobao._parse_search_page",
                    return_value=[_product(1, query="主关键词", page=1)],
                ),
                patch("app.product_sources.taobao.time.sleep") as sleep,
            ):
                adapter = TaobaoPlaywrightAdapter()
                first = adapter.collect_candidates(ProductSearchRequest(
                    queries=("主关键词",), output_dir=Path(directory), pages=1,
                ))
                second = adapter.collect_candidates(ProductSearchRequest(
                    queries=("主关键词",), output_dir=Path(directory), pages=1,
                ))

        self.assertEqual(first.audit["status"], TaobaoCollectionStatus.SUCCESS)
        self.assertEqual(second.audit["status"], TaobaoCollectionStatus.SUCCESS)
        self.assertEqual(page.goto.call_count, 2)
        sleep.assert_called_once()
        self.assertGreaterEqual(float(sleep.call_args.args[0]), 6.0)

    def test_access_gate_stops_when_risk_state_write_fails(self) -> None:
        """门禁状态持久化失败时仍须失败关闭，不能继续后续关键词。"""

        page = _page_mock()
        page.goto.side_effect = lambda url, **_kwargs: (
            setattr(page, "url", url) or SimpleNamespace(status=429)
        )
        context = MagicMock()
        context.new_page.return_value = page
        manager = _playwright_manager()

        with (
            tempfile.TemporaryDirectory() as directory,
            patch("app.product_sources.taobao.sync_playwright", return_value=manager),
            patch("app.product_sources.taobao.taobao_browser_context", return_value=nullcontext(context)),
            patch("app.product_sources.taobao.taobao_authentication_mode", return_value="persistent_profile"),
            patch(
                "app.product_sources.taobao._record_access_gate",
                side_effect=OSError("risk state is read-only"),
            ),
            patch("app.product_sources.taobao.time.sleep") as sleep,
        ):
            result = TaobaoPlaywrightAdapter().collect_candidates(ProductSearchRequest(
                queries=("主关键词", "近义词"), output_dir=Path(directory), pages=1,
            ))

        self.assertEqual(page.goto.call_count, 1)
        sleep.assert_not_called()
        self.assertEqual(result.audit["status"], TaobaoCollectionStatus.BLOCKED)
        self.assertEqual(result.audit["stop_reason"], "access_gate")
        self.assertEqual(result.audit["risk_guard"]["state_write_error"], "OSError")
        self.assertTrue(any(
            item.get("issue") == "risk_state_write_failed"
            for item in result.audit["issues"]
        ))

    def test_search_browser_start_failure_has_no_attempted_pages(self) -> None:
        """Profile 或 Chromium 启动失败不能误报为已尝试搜索页面。"""

        manager = _playwright_manager()
        with (
            tempfile.TemporaryDirectory() as directory,
            patch("app.product_sources.taobao.sync_playwright", return_value=manager),
            patch(
                "app.product_sources.taobao.taobao_browser_context",
                side_effect=RuntimeError("Profile lock timeout"),
            ),
            patch("app.product_sources.taobao.taobao_authentication_mode", return_value="persistent_profile"),
        ):
            result = TaobaoPlaywrightAdapter().collect_candidates(ProductSearchRequest(
                queries=("主关键词", "近义词"),
                output_dir=Path(directory),
                pages=1,
            ))

        self.assertEqual(result.audit["requested_page_count"], 2)
        self.assertEqual(result.audit["attempted_page_count"], 0)
        self.assertEqual(result.audit["status"], TaobaoCollectionStatus.ERROR)
        self.assertEqual(result.audit["issues"][0]["stage"], "browser")

    def test_detail_browser_start_failure_keeps_planned_and_attempted_distinct(self) -> None:
        """详情计划已形成但浏览器未启动时，实际导航次数必须保持为零。"""

        records = tuple(
            _product(index, query="主关键词", page=1)
            for index in range(2)
        )
        manager = _playwright_manager()
        with (
            tempfile.TemporaryDirectory() as directory,
            patch("app.product_sources.taobao.sync_playwright", return_value=manager),
            patch(
                "app.product_sources.taobao.taobao_browser_context",
                side_effect=RuntimeError("Chromium failed to launch"),
            ),
            patch("app.product_sources.taobao.taobao_authentication_mode", return_value="persistent_profile"),
        ):
            result = TaobaoPlaywrightAdapter().enrich_details(ProductDetailRequest(
                records=records,
                output_dir=Path(directory),
                limit=2,
            ))

        self.assertEqual(result.audit["detail_planned_count"], 2)
        self.assertEqual(result.audit["detail_attempted_count"], 0)
        self.assertEqual(result.audit["detail_skipped_count"], 2)
        self.assertEqual(result.audit["status"], TaobaoCollectionStatus.ERROR)
        self.assertEqual(result.audit["issues"][0]["stage"], "browser")

    def test_detail_access_gate_stops_later_navigation_and_skips_remaining(self) -> None:
        """首个详情页命中门禁后停止导航，其余候选保持未尝试。"""

        records = tuple(
            {key: value for key, value in _product(index, query="主关键词", page=1).items()
             if key != "detail_status"}
            for index in range(3)
        )
        page = _page_mock()

        def blocked_navigation(url: str, **_kwargs: object) -> SimpleNamespace:
            page.url = url
            return SimpleNamespace(status=429)

        page.goto.side_effect = blocked_navigation
        context = MagicMock()
        context.new_page.return_value = page
        manager = _playwright_manager()

        with (
            tempfile.TemporaryDirectory() as directory,
            patch("app.product_sources.taobao.sync_playwright", return_value=manager),
            patch("app.product_sources.taobao.taobao_browser_context", return_value=nullcontext(context)),
            patch("app.product_sources.taobao.taobao_authentication_mode", return_value="persistent_profile"),
            patch("app.product_sources.taobao._parse_detail_page") as parse,
            patch("app.product_sources.taobao.time.sleep") as sleep,
        ):
            result = TaobaoPlaywrightAdapter().enrich_details(ProductDetailRequest(
                records=records,
                output_dir=Path(directory),
                limit=3,
            ))

        self.assertEqual(page.goto.call_count, 1)
        self.assertEqual(page.mouse.wheel.call_count, 0)
        parse.assert_not_called()
        sleep.assert_not_called()
        self.assertEqual(
            [record["detail_status"] for record in result.records],
            ["captcha_or_login_page", "not_attempted", "not_attempted"],
        )
        self.assertEqual(result.audit["detail_planned_count"], 3)
        self.assertEqual(result.audit["detail_attempted_count"], 1)
        self.assertEqual(result.audit["detail_succeeded_count"], 0)
        self.assertEqual(result.audit["detail_skipped_count"], 2)
        self.assertEqual(len(result.audit["detail_audits"]), 1)
        self.assertEqual(result.audit["status"], TaobaoCollectionStatus.BLOCKED)

    def test_detail_images_merge_with_search_card_images_for_same_product(self) -> None:
        """详情补图只扩充当前商品，并保留搜索卡片主图。"""

        record = _product(1, query="主关键词", page=1)
        record["designExtension"]["design_pictures"] = [
            "//img.alicdn.com/item.jpg_80x80.jpg",
        ]
        page = _page_mock()
        context = MagicMock()
        context.new_page.return_value = page
        manager = _playwright_manager()

        with (
            tempfile.TemporaryDirectory() as directory,
            patch("app.product_sources.taobao.sync_playwright", return_value=manager),
            patch("app.product_sources.taobao.taobao_browser_context", return_value=nullcontext(context)),
            patch("app.product_sources.taobao.taobao_authentication_mode", return_value="persistent_profile"),
            patch("app.product_sources.taobao._parse_detail_page", return_value={
                "title": "商品 1",
                "description": "详情",
                "price": "¥99",
                "images": [
                    "https://img.alicdn.com/item.jpg_430x430q90.jpg",
                    "https://img.alicdn.com/detail-a.jpg_.webp",
                    "https://img.alicdn.com/detail-b.jpg",
                ],
            }),
            patch("app.product_sources.taobao._load_lazy_detail_content") as load_content,
        ):
            result = TaobaoPlaywrightAdapter().enrich_details(ProductDetailRequest(
                records=(record,), output_dir=Path(directory), limit=1,
            ))

        self.assertEqual(result.records[0]["designExtension"]["design_pictures"], [
            "https://img.alicdn.com/item.jpg",
            "https://img.alicdn.com/detail-a.jpg",
            "https://img.alicdn.com/detail-b.jpg",
        ])
        self.assertEqual(result.audit["detail_audits"][0]["search_card_image_count"], 1)
        self.assertEqual(result.audit["detail_audits"][0]["detail_image_count"], 3)
        self.assertEqual(result.audit["detail_audits"][0]["merged_image_count"], 3)
        load_content.assert_called_once_with(page)


if __name__ == "__main__":
    unittest.main()
