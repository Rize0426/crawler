"""Amazon 与淘宝商品数据源的统一边界。"""

from app.product_sources.contracts import (
    BROWSER_SEARCH_PAGES_PER_QUERY,
    BROWSER_SEARCH_QUERY_LIMIT,
    CollectionOperation,
    MAX_DETAIL_ENRICHMENT_COUNT,
    MAX_SEARCH_PAGE_REQUESTS,
    ProductCollectionResult,
    ProductDetailRequest,
    ProductSearchRequest,
    ProductSourceAdapter,
    ProductSourceKind,
    SEARCH_CANDIDATES_PER_PAGE,
    TOP_PRODUCT_COUNT,
)
from app.product_sources.routing import (
    ProductSourceRoute,
    adapter_for_language,
    source_route_for_language,
    source_route_for_source,
)
from app.product_sources.amazon import AmazonPlaywrightAdapter
from app.product_sources.registry import default_adapters
from app.product_sources.taobao import (
    TaobaoAccessBlocked,
    TaobaoCollectionError,
    TaobaoCollectionStatus,
    TaobaoPlaywrightAdapter,
    ensure_taobao_search_succeeded,
)

__all__ = [
    "BROWSER_SEARCH_PAGES_PER_QUERY",
    "BROWSER_SEARCH_QUERY_LIMIT",
    "CollectionOperation",
    "MAX_DETAIL_ENRICHMENT_COUNT",
    "MAX_SEARCH_PAGE_REQUESTS",
    "ProductCollectionResult",
    "ProductDetailRequest",
    "ProductSearchRequest",
    "ProductSourceAdapter",
    "ProductSourceKind",
    "SEARCH_CANDIDATES_PER_PAGE",
    "TOP_PRODUCT_COUNT",
    "ProductSourceRoute",
    "adapter_for_language",
    "source_route_for_language",
    "source_route_for_source",
    "AmazonPlaywrightAdapter",
    "TaobaoPlaywrightAdapter",
    "TaobaoAccessBlocked",
    "TaobaoCollectionError",
    "TaobaoCollectionStatus",
    "ensure_taobao_search_succeeded",
    "default_adapters",
]
