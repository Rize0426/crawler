"""商品数据源适配器注册表。"""

from __future__ import annotations

from typing import Any

from app.product_sources.amazon import AmazonPlaywrightAdapter
from app.product_sources.contracts import ProductSourceKind
from app.product_sources.taobao import TaobaoPlaywrightAdapter


def default_adapters() -> dict[ProductSourceKind, Any]:
    """分别构造 Amazon 与淘宝适配器，保持平台实现彼此独立。"""

    return {
        ProductSourceKind.AMAZON: AmazonPlaywrightAdapter(),
        ProductSourceKind.TAOBAO: TaobaoPlaywrightAdapter(),
    }
