"""Amazon 商品采集适配器。

本模块保持原有 ``amazon_browser_collect`` 调用参数不变，并与淘宝的持久化
Profile、Xvfb、访问锁和门禁状态完全隔离。
"""

from __future__ import annotations

from app.product_sources.contracts import (
    CollectionOperation,
    ProductCollectionResult,
    ProductDetailRequest,
    ProductSearchRequest,
    ProductSourceKind,
)


class AmazonPlaywrightAdapter:
    """把已有 Amazon Playwright 采集器包装成统一数据源契约。"""

    kind = ProductSourceKind.AMAZON

    def normalize_image_url(self, url: str) -> str:
        """委托单图工作流已有的 Amazon 原图 URL 规范化规则。"""

        from app.single_image_generation.workflow import _amazon_original_image_url

        return _amazon_original_image_url(url)

    def collect_candidates(self, request: ProductSearchRequest) -> ProductCollectionResult:
        """调用现有 Amazon 采集器，保证旧数据源行为不发生变化。"""

        from amazon_browser_collect import collect_amazon

        records, audit = collect_amazon(
            queries=list(request.queries), pages=request.pages, details=0,
            headed=request.headed, save_html=False, delay_ms=300,
        )
        return ProductCollectionResult(self.kind, CollectionOperation.SEARCH, records, audit)

    def enrich_details(self, request: ProductDetailRequest) -> ProductCollectionResult:
        """复用原有 Amazon 详情页抓取逻辑补全候选。"""

        from amazon_browser_collect import collect_amazon

        records, audit = collect_amazon(
            queries=[], pages=1, details=request.limit, headed=request.headed,
            save_html=False, delay_ms=300, products=[dict(item) for item in request.records],
        )
        return ProductCollectionResult(self.kind, CollectionOperation.DETAIL, records, audit)
