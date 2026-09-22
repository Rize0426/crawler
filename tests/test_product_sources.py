"""离线验证 Amazon/淘宝商品数据源的统一契约与语言路由。"""

from __future__ import annotations

import unittest
from pathlib import Path
from unittest.mock import patch

from app.product_sources import (
    CollectionOperation,
    ProductCollectionResult,
    ProductDetailRequest,
    ProductSearchRequest,
    ProductSourceKind,
    adapter_for_language,
    source_route_for_language,
)
from app.product_sources.playwright import _page_has_access_gate, _storage_state_path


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

    def test_taobao_storage_state_path_is_optional_and_environment_driven(self) -> None:
        """登录态路径由部署环境提供，未配置时保持匿名采集。"""

        with patch.dict("os.environ", {"TAOBAO_STORAGE_STATE": ""}, clear=False):
            self.assertIsNone(_storage_state_path())
        with patch.dict("os.environ", {"TAOBAO_STORAGE_STATE": "/run/secrets/taobao.json"}, clear=False):
            self.assertEqual(_storage_state_path().as_posix(), "/run/secrets/taobao.json")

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

    def test_detail_request_requires_records_and_positive_limit(self) -> None:
        with self.assertRaisesRegex(ValueError, "至少需要一条"):
            ProductDetailRequest(records=(), output_dir=Path("output"))
        with self.assertRaisesRegex(ValueError, "数量"):
            ProductDetailRequest(records=({"id": "1"},), output_dir=Path("output"), limit=0)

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
