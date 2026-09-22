"""Amazon 与淘宝商品数据源的统一边界。"""

from app.product_sources.contracts import (
    CollectionOperation,
    ProductCollectionResult,
    ProductDetailRequest,
    ProductSearchRequest,
    ProductSourceAdapter,
    ProductSourceKind,
)
from app.product_sources.routing import (
    ProductSourceRoute,
    adapter_for_language,
    source_route_for_language,
)
from app.product_sources.playwright import (
    AmazonPlaywrightAdapter,
    TaobaoPlaywrightAdapter,
    default_adapters,
)

__all__ = [
    "CollectionOperation",
    "ProductCollectionResult",
    "ProductDetailRequest",
    "ProductSearchRequest",
    "ProductSourceAdapter",
    "ProductSourceKind",
    "ProductSourceRoute",
    "adapter_for_language",
    "source_route_for_language",
    "AmazonPlaywrightAdapter",
    "TaobaoPlaywrightAdapter",
    "default_adapters",
]
