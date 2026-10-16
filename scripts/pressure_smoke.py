"""20 商品批次容量冒烟脚本。

该脚本验证批次上限、商品/SKU 统计、逐商品 worker 执行和批量产物数量；
不调用外部采集、文案或生图服务，因此适合本地离线容量基线。
"""

from __future__ import annotations

import sys
import time
from pathlib import Path

# 允许从项目根目录直接执行，并复用 scripts 下的 HTTP 验收 helper。
ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.api_integration_smoke import build_draft, request, assert_status


def main() -> int:
    """创建 20 个单 SKU 商品，通过真实队列并发执行后核对终态和产物。"""

    base_url = "http://127.0.0.1:8000"
    status, batch, _ = request(base_url, "POST", "/api/v1/batches", {"name": "20 商品容量冒烟"})
    assert_status(status, 201, "创建容量批次")
    batch_id = batch["id"]
    product_ids: list[str] = []
    for index in range(20):
        draft = build_draft()
        draft.spu.value = f"PRESSURE-{index:02d}"
        draft.skus[0].sku.value = f"PRESSURE-SKU-{index:02d}"
        status, product, _ = request(base_url, "POST", f"/api/v1/batches/{batch_id}/products", draft.model_dump(mode="json"))
        assert_status(status, 201, f"创建商品 {index + 1}")
        product_ids.append(product["id"])

    status, detail, _ = request(base_url, "GET", f"/api/v1/batches/{batch_id}")
    assert_status(status, 200, "读取容量批次")
    assert (detail["product_count"], detail["sku_count"]) == (20, 20), detail
    for product_id in product_ids:
        status, _, _ = request(base_url, "POST", f"/api/v1/products/{product_id}/confirm")
        assert_status(status, 200, "确认容量商品")
    status, _, _ = request(base_url, "POST", f"/api/v1/batches/{batch_id}/run")
    assert_status(status, 202, "运行容量批次")

    terminal = {"completed", "completed_with_blockers", "failed", "cancelled"}
    deadline = time.monotonic() + 30 * 60
    while True:
        status, detail, _ = request(base_url, "GET", f"/api/v1/batches/{batch_id}")
        assert_status(status, 200, "读取容量执行状态")
        if detail["products"] and all(product["status"] in terminal for product in detail["products"]):
            break
        if time.monotonic() >= deadline:
            raise TimeoutError(f"20 商品批次在 30 分钟内未收口: {detail['status']}")
        time.sleep(2)

    assert detail["status"] in {"completed", "completed_with_blockers", "cancelled"}, detail
    status, artifacts, _ = request(base_url, "GET", f"/api/v1/batches/{batch_id}/artifacts")
    assert_status(status, 200, "读取容量产物")
    kinds = [artifact["kind"] for artifact in artifacts]
    assert kinds.count("batch_full_draft") == 1, kinds
    assert kinds.count("optimized_copy") == len(product_ids), kinds
    print({"ok": True, "batch_id": batch_id, "product_count": detail["product_count"],
           "sku_count": detail["sku_count"], "artifact_count": len(artifacts)})
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
