"""网页工作台 API/worker 联调冒烟脚本。

脚本按真实用户链路调用 HTTP API；可选的 ``--drain-local`` 会在提交队列后
同步执行本地 actor，便于没有启动 Dramatiq worker 时验收状态推进和 Excel 产物。
该文件属于 scripts/ 验收工具，不承载业务逻辑。
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

# 允许从项目根目录或 scripts/ 目录直接执行验收脚本。
ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.domain.contracts import ProductDraft, SourceField, SkuDraft


def request(base_url: str, method: str, path: str, payload: Any = None) -> tuple[int, Any, bytes]:
    """发起 JSON 请求并同时保留二进制响应，下载接口可复用同一 helper。"""

    body = None if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {"Accept": "application/json"}
    if body is not None:
        headers["Content-Type"] = "application/json"
    try:
        with urlopen(Request(f"{base_url}{path}", data=body, headers=headers, method=method), timeout=20) as response:
            raw = response.read()
            content_type = response.headers.get("content-type", "")
            return response.status, (json.loads(raw) if "json" in content_type else None), raw
    except HTTPError as error:
        raw = error.read()
        try:
            detail = json.loads(raw)
        except json.JSONDecodeError:
            detail = raw.decode("utf-8", errors="replace")
        return error.code, detail, raw
    except URLError as error:
        raise RuntimeError(f"无法连接 API: {error}") from error


def assert_status(actual: int, expected: int, message: str) -> None:
    """统一断言 HTTP 状态码，失败时输出可直接定位的上下文。"""

    if actual != expected:
        raise AssertionError(f"{message}: expected {expected}, got {actual}")


def build_draft() -> ProductDraft:
    """构造最小可确认商品；图片和事实字段故意留空，运行后应产生阻塞草稿。"""

    draft = ProductDraft()
    draft.title = SourceField(value="Smoke Test Product")
    draft.spu = SourceField(value=f"SMOKE-{int(time.time())}")
    draft.category_id = SourceField(value="CAT-001", confirmed=True)
    draft.skus = [SkuDraft(sku=SourceField(value=f"SKU-{int(time.time())}"))]
    return draft


def main() -> int:
    parser = argparse.ArgumentParser(description="API/worker 联调冒烟验证")
    parser.add_argument("--base-url", default="http://127.0.0.1:8000", help="API 根地址")
    parser.add_argument("--drain-local", action="store_true", help="提交队列后同步执行本地 worker actor")
    args = parser.parse_args()
    base_url = args.base_url.rstrip("/")

    status, health, _ = request(base_url, "GET", "/health")
    assert_status(status, 200, "health")
    assert health.get("status") == "ok"

    status, batch, _ = request(base_url, "POST", "/api/v1/batches", {"name": "联调冒烟批次"})
    assert_status(status, 201, "创建批次")
    batch_id = batch["id"]

    draft = build_draft()
    status, created, _ = request(base_url, "POST", f"/api/v1/batches/{batch_id}/products", draft.model_dump(mode="json"))
    assert_status(status, 201, "创建商品")
    product_id = created["id"]

    stale = json.loads(json.dumps(created, ensure_ascii=False))
    stale["title"]["value"] = "stale edit"
    status, conflict, _ = request(base_url, "PATCH", f"/api/v1/products/{product_id}", {"version": 0, "draft": stale})
    assert_status(status, 422, "非法版本应被 Pydantic 拒绝")
    status, conflict, _ = request(base_url, "PATCH", f"/api/v1/products/{product_id}", {"version": created["version"], "draft": stale})
    assert_status(status, 200, "首次保存")
    status, conflict, _ = request(base_url, "PATCH", f"/api/v1/products/{product_id}", {"version": created["version"], "draft": stale})
    assert_status(status, 409, "过期版本冲突")
    assert conflict["detail"]["code"] == "VERSION_CONFLICT"

    status, validation, _ = request(base_url, "POST", f"/api/v1/batches/{batch_id}/validate")
    assert_status(status, 200, "批次校验")
    assert validation["valid"] is True, validation
    status, confirmed, _ = request(base_url, "POST", f"/api/v1/products/{product_id}/confirm")
    assert_status(status, 200, "确认商品")
    status, _, _ = request(base_url, "POST", f"/api/v1/batches/{batch_id}/run")
    assert_status(status, 202, "运行批次")

    if args.drain_local:
        # API 已完成入队；这里直接调用 actor，验证数据库状态和导出闭环。
        from app.worker.actors import run_product

        run_product(product_id)

    status, detail, _ = request(base_url, "GET", f"/api/v1/batches/{batch_id}")
    assert_status(status, 200, "读取批次详情")
    if args.drain_local:
        assert detail["status"] == "completed_with_blockers", detail
        assert detail["products"][0]["status"] == "completed_with_blockers", detail

        status, artifacts, _ = request(base_url, "GET", f"/api/v1/batches/{batch_id}/artifacts")
        assert_status(status, 200, "产物列表")
        assert len(artifacts) >= 3, artifacts
        status, _, raw = request(base_url, "GET", f"/api/v1/artifacts/{artifacts[0]['id']}/download")
        assert_status(status, 200, "产物下载")
        assert raw, "下载响应为空"

    print(json.dumps({
        "ok": True,
        "batch_id": batch_id,
        "product_id": product_id,
        "status": detail["status"],
        "drained_local": args.drain_local,
    }, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (AssertionError, RuntimeError) as error:
        print(f"联调失败: {error}", file=sys.stderr)
        raise SystemExit(1) from error
