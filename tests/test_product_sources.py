"""离线验证 Amazon/淘宝商品数据源的统一契约与语言路由。"""

from __future__ import annotations

import unittest
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from app.product_sources import (
    MAX_DETAIL_ENRICHMENT_COUNT,
    MAX_SEARCH_PAGE_REQUESTS,
    CollectionOperation,
    ProductCollectionResult,
    ProductDetailRequest,
    ProductSearchRequest,
    ProductSourceKind,
    adapter_for_language,
    source_route_for_language,
    source_route_for_source,
)
from app.product_sources.amazon import AmazonPlaywrightAdapter
from app.product_sources.taobao import (
    TaobaoAccessBlocked,
    TaobaoCollectionError,
    TaobaoCollectionStatus,
    TaobaoPlaywrightAdapter,
    _page_has_access_gate,
    _request_delay_seconds,
    ensure_taobao_search_succeeded,
)
from app.product_sources.taobao_browser import _storage_state_path, taobao_browser_context


class _StubAdapter:
    """仅用于验证注册表选择，不执行真实网络请求。"""

    def __init__(self, kind: ProductSourceKind) -> None:
        self.kind = kind

    def collect_candidates(self, request: ProductSearchRequest) -> ProductCollectionResult:
        return ProductCollectionResult(self.kind, CollectionOperation.SEARCH, [], {})

    def enrich_details(self, request: ProductDetailRequest) -> ProductCollectionResult:
        return ProductCollectionResult(self.kind, CollectionOperation.DETAIL, list(request.records), {})

    def normalize_image_url(self, url: str) -> str:
        return url.strip()


class ProductSourceContractTests(unittest.TestCase):
    """覆盖不依赖 Playwright 或真实站点的数据源边界。"""

    def test_language_routes_to_expected_source_and_description_fields(self) -> None:
        english = source_route_for_language("en")
        chinese = source_route_for_language("zh-CN")

        self.assertEqual(english.source, ProductSourceKind.AMAZON)
        self.assertEqual(english.search_keyword_field, "search_keyword_en")
        self.assertEqual(english.product_description_field, "product_description_en")
        self.assertEqual(chinese.source, ProductSourceKind.TAOBAO)
        self.assertEqual(chinese.search_keyword_field, "search_keyword_zh")
        self.assertEqual(chinese.product_description_field, "product_description_zh")

    def test_source_route_is_independent_from_copy_language(self) -> None:
        """亚马逊中文文案任务仍使用亚马逊英文检索字段。"""

        amazon = source_route_for_source(ProductSourceKind.AMAZON)
        taobao = source_route_for_source(ProductSourceKind.TAOBAO)
        self.assertEqual(amazon.language.value, "en")
        self.assertEqual(amazon.search_keyword_field, "search_keyword_en")
        self.assertEqual(taobao.language.value, "zh-CN")
        self.assertEqual(taobao.search_keyword_field, "search_keyword_zh")

    def test_taobao_access_gate_is_detected_from_body_text(self) -> None:
        """淘宝正文停在登录或验证页时必须进入采集审计，而不是静默空结果。"""

        self.assertTrue(_page_has_access_gate(
            "https://s.taobao.com/search?q=test", "", "亲，请登录 加载中..."
        ))
        self.assertFalse(_page_has_access_gate(
            "https://s.taobao.com/search?q=test", "淘宝搜索", "亲，请登录 商品标题 商品详情"
        ))
        self.assertFalse(_page_has_access_gate(
            "https://s.taobao.com/search?q=test", "淘宝搜索", "商品标题 商品详情"
        ))
        self.assertFalse(_page_has_access_gate(
            "https://s.taobao.com/search?q=test", "淘宝搜索", "登录 验证 商品标题 商品详情"
        ))
        self.assertTrue(_page_has_access_gate(
            "https://s.taobao.com/search?q=test", "淘宝搜索", "加载中...",
            '<script src="/_____tmd_____/punish"></script>',
        ))
        self.assertFalse(_page_has_access_gate(
            "https://s.taobao.com/search?q=test", "淘宝搜索", "正常商品列表",
            '<script src="/security/secdev.js?x5sec=1"></script>',
        ))

    def test_taobao_weak_security_scripts_do_not_become_access_gate(self) -> None:
        """弱安全脚本标记不能在零候选时被搜索流程升级为门禁。"""

        from app.product_sources.taobao import _has_strong_gate_marker

        self.assertFalse(_has_strong_gate_marker(["html:x5sec", "html:secdev"]))
        self.assertTrue(_has_strong_gate_marker(["html:x5sec", "body:验证码"]))

    def test_taobao_storage_state_path_is_optional_and_environment_driven(self) -> None:
        """登录态路径由部署环境提供，未配置时保持匿名采集。"""

        with patch.dict("os.environ", {"TAOBAO_STORAGE_STATE": ""}, clear=False):
            self.assertIsNone(_storage_state_path())
        with patch.dict("os.environ", {"TAOBAO_STORAGE_STATE": "/run/secrets/taobao.json"}, clear=False):
            self.assertEqual(_storage_state_path().as_posix(), "/run/secrets/taobao.json")

    def test_taobao_persistent_profile_forces_headed_context_and_native_user_agent(self) -> None:
        """持久 Profile 必须使用有头上下文，且不能注入异常的简写 UA。"""

        with tempfile.TemporaryDirectory() as directory, patch.dict(
            "os.environ", {"TAOBAO_PROFILE_DIR": directory}, clear=False,
        ):
            context = MagicMock()
            chromium = MagicMock()
            chromium.launch_persistent_context.return_value = context
            playwright = SimpleNamespace(chromium=chromium)
            prelaunch_observations: list[tuple[Path, int, bool]] = []

            def prelaunch_check(profile_dir: Path | None) -> None:
                """记录启动前检查发生时 Chromium 尚未启动且锁文件已存在。"""

                assert profile_dir is not None
                prelaunch_observations.append((
                    profile_dir,
                    chromium.launch_persistent_context.call_count,
                    (profile_dir / ".crawler-profile.lock").is_file(),
                ))

            with taobao_browser_context(
                playwright, headed=False, prelaunch_check=prelaunch_check,
            ) as opened:
                self.assertIs(opened, context)

            args, kwargs = chromium.launch_persistent_context.call_args
            self.assertEqual(Path(args[0]), Path(directory).resolve())
            self.assertFalse(kwargs["headless"])
            self.assertEqual(kwargs["locale"], "zh-CN")
            self.assertNotIn("user_agent", kwargs)
            chromium.launch.assert_not_called()
            context.close.assert_called_once()
            self.assertTrue((Path(directory) / ".crawler-profile.lock").is_file())
            self.assertEqual(
                prelaunch_observations, [(Path(directory).resolve(), 0, True)],
            )

    def test_taobao_storage_state_fallback_stays_available_without_profile(self) -> None:
        """尚未启用 Profile 的部署继续使用旧 storage_state，不影响渐进迁移。"""

        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "state.json"
            state_path.write_text("{}", encoding="utf-8")
            context = MagicMock()
            browser = MagicMock()
            browser.new_context.return_value = context
            chromium = MagicMock()
            chromium.launch.return_value = browser
            playwright = SimpleNamespace(chromium=chromium)
            with patch.dict(
                "os.environ",
                {"TAOBAO_PROFILE_DIR": "", "TAOBAO_STORAGE_STATE": str(state_path)},
                clear=False,
            ):
                with taobao_browser_context(playwright, headed=False):
                    pass

            chromium.launch.assert_called_once_with(headless=True)
            browser.new_context.assert_called_once_with(
                locale="zh-CN", storage_state=str(state_path),
            )
            context.close.assert_called_once()
            browser.close.assert_called_once()

    def test_taobao_blocked_and_error_statuses_raise_distinct_errors(self) -> None:
        """门禁、采集异常和正常零结果必须保持三个独立业务结论。"""

        with self.assertRaises(TaobaoAccessBlocked) as blocked:
            ensure_taobao_search_succeeded({
                "status": TaobaoCollectionStatus.BLOCKED,
                "blocked_page_count": 1,
            })
        self.assertEqual(blocked.exception.code, "TAOBAO_ACCESS_BLOCKED")
        with self.assertRaises(TaobaoCollectionError) as failed:
            ensure_taobao_search_succeeded({
                "status": TaobaoCollectionStatus.ERROR,
                "error_page_count": 1,
            })
        self.assertEqual(failed.exception.code, "TAOBAO_COLLECTION_ERROR")
        ensure_taobao_search_succeeded({
            "status": TaobaoCollectionStatus.SUCCESS,
            "parsed_count": 0,
        })

    def test_amazon_adapter_does_not_read_taobao_profile_configuration(self) -> None:
        """淘宝 Profile 环境变量不得改变 Amazon 的原有采集调用参数。"""

        request = ProductSearchRequest(
            queries=("travel bottle",), output_dir=Path("output"), pages=2, headed=False,
        )
        with patch.dict(
            "os.environ", {"TAOBAO_PROFILE_DIR": "/data/taobao-profile"}, clear=False,
        ), patch(
            "app.product_sources.amazon.collector.collect_amazon", return_value=([], {})
        ) as collect:
            result = AmazonPlaywrightAdapter().collect_candidates(request)

        collect.assert_called_once_with(
            queries=["travel bottle"], pages=2, details=0,
            headed=False, save_html=False, delay_ms=300,
        )
        self.assertEqual(result.source, ProductSourceKind.AMAZON)

    def test_search_request_normalizes_queries_and_rejects_invalid_pages(self) -> None:
        request = ProductSearchRequest(
            queries=(" 保温杯 ", "", "保温杯", "通勤水杯"),
            output_dir=Path("output"),
            pages=2,
        )

        self.assertEqual(request.queries, ("保温杯", "通勤水杯"))
        with self.assertRaisesRegex(ValueError, "至少需要一个"):
            ProductSearchRequest(queries=(" ",), output_dir=Path("output"))
        with self.assertRaisesRegex(ValueError, "页数"):
            ProductSearchRequest(queries=("mug",), output_dir=Path("output"), pages=0)
        self.assertEqual(MAX_SEARCH_PAGE_REQUESTS, 5)
        ProductSearchRequest(
            queries=("主关键词", "近义词", "场景词", "材质词", "外观词"),
            output_dir=Path("output"), pages=1,
        )
        with self.assertRaisesRegex(ValueError, "最多请求 5 页"):
            ProductSearchRequest(
                queries=("主关键词", "近义词", "场景词"),
                output_dir=Path("output"), pages=2,
            )

    def test_detail_request_requires_records_and_positive_limit(self) -> None:
        with self.assertRaisesRegex(ValueError, "至少需要一条"):
            ProductDetailRequest(records=(), output_dir=Path("output"))
        with self.assertRaisesRegex(ValueError, "数量"):
            ProductDetailRequest(records=({"id": "1"},), output_dir=Path("output"), limit=0)
        self.assertEqual(MAX_DETAIL_ENRICHMENT_COUNT, 10)
        with self.assertRaisesRegex(ValueError, "最多处理 10 个"):
            ProductDetailRequest(
                records=tuple({"id": str(index)} for index in range(11)),
                output_dir=Path("output"), limit=11,
            )

    def test_taobao_request_delay_defaults_to_five_to_twelve_seconds(self) -> None:
        """未覆盖环境变量时使用 5～12 秒抖动，弱风险标记进一步放慢。"""

        with patch.dict("os.environ", {}, clear=True), patch(
            "app.product_sources.taobao.random.uniform", side_effect=[8500, 12750],
        ) as uniform:
            self.assertEqual(_request_delay_seconds(), 8.5)
            self.assertEqual(_request_delay_seconds(risk_markers=["html:x5sec"]), 12.75)
        self.assertEqual(
            uniform.call_args_list,
            [unittest.mock.call(5000, 12000), unittest.mock.call(7500, 18000)],
        )

    def test_taobao_image_url_restores_common_cdn_thumbnail_suffixes(self) -> None:
        """淘宝派生缩略图应还原原图 URL，普通商品 URL 不应被改写。"""

        adapter = TaobaoPlaywrightAdapter()
        self.assertEqual(
            adapter.normalize_image_url("//img.alicdn.com/item.jpg_80x80.jpg"),
            "https://img.alicdn.com/item.jpg",
        )
        self.assertEqual(
            adapter.normalize_image_url("https://img.alicdn.com/item_430x430q90.jpg"),
            "https://img.alicdn.com/item.jpg",
        )
        self.assertEqual(
            adapter.normalize_image_url("https://img.alicdn.com/item.jpg_.webp"),
            "https://img.alicdn.com/item.jpg",
        )
        self.assertEqual(
            adapter.normalize_image_url(
                "https://g-search3.alicdn.com/img/item.jpg_580x580q90.jpg_.webp"
            ),
            "https://g-search3.alicdn.com/img/item.jpg",
        )
        self.assertEqual(
            adapter.normalize_image_url("https://img.alicdn.com/item.jpg?version=2"),
            "https://img.alicdn.com/item.jpg?version=2",
        )

    def test_collection_result_adds_stable_audit_fields(self) -> None:
        result = ProductCollectionResult(
            source=ProductSourceKind.TAOBAO,
            operation=CollectionOperation.SEARCH,
            records=[{"id": "123", "title": "保温杯"}],
            audit={"source": "untrusted", "elapsed_ms": 12},
        )

        self.assertEqual(result.audit["source"], "taobao")
        self.assertEqual(result.audit["operation"], "search")
        self.assertEqual(result.audit["record_count"], 1)
        self.assertEqual(result.audit["elapsed_ms"], 12)

    def test_adapter_registry_never_falls_back_across_platforms(self) -> None:
        amazon = _StubAdapter(ProductSourceKind.AMAZON)
        taobao = _StubAdapter(ProductSourceKind.TAOBAO)
        adapters = {ProductSourceKind.AMAZON: amazon, ProductSourceKind.TAOBAO: taobao}

        self.assertIs(adapter_for_language("en", adapters), amazon)
        self.assertIs(adapter_for_language("zh-CN", adapters), taobao)
        with self.assertRaisesRegex(LookupError, "taobao"):
            adapter_for_language("zh-CN", {ProductSourceKind.AMAZON: amazon})


if __name__ == "__main__":
    unittest.main()
