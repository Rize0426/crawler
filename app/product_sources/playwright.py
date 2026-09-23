"""商品 Playwright 适配器的兼容导出层。

新代码应直接从 ``amazon``、``taobao`` 或 ``registry`` 导入。这里不包含任何
浏览器启动逻辑，避免历史导入路径把淘宝配置传播到 Amazon。
"""

from app.product_sources.amazon import AmazonPlaywrightAdapter
from app.product_sources.registry import default_adapters
from app.product_sources.taobao import (
    TaobaoPlaywrightAdapter,
    _access_gate_markers,
    _page_has_access_gate,
    _storage_state_path,
)

__all__ = [
    "AmazonPlaywrightAdapter",
    "TaobaoPlaywrightAdapter",
    "default_adapters",
]
