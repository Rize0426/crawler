"""HTTP CRUD/validation smoke; --drain-local runs an isolated offline worker flow."""

from __future__ import annotations

import argparse
from contextlib import nullcontext
import json
from pathlib import Path
import sys
import time
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.domain.contracts import FieldSource, ProductDraft, SourceField, SkuDraft
from scripts.smoke_support import client_request, isolated_runtime, sample_image


def request(base_url: str, method: str, path: str, payload: Any = None) -> tuple[int, Any, bytes]:
    body = None if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {"Accept": "application/json"}
    if body is not None:
        headers["Content-Type"] = "application/json"
    return raw_request(base_url, method, path, body, headers)


def raw_request(base_url, method, path, body, headers):
    try:
        with urlopen(Request(f"{base_url}{path}", data=body, headers=headers, method=method), timeout=30) as response:
            raw = response.read()
            return response.status, (json.loads(raw) if "json" in response.headers.get("content-type", "") else None), raw
    except HTTPError as error:
        raw = error.read()
        try:
            detail = json.loads(raw)
        except json.JSONDecodeError:
            detail = raw.decode("utf-8", errors="replace")
        return error.code, detail, raw
    except URLError as error:
        raise RuntimeError(f"Cannot connect to API: {error}") from error


def assert_status(actual: int, expected: int, message: str) -> None:
    if actual != expected:
        raise AssertionError(f"{message}: expected {expected}, got {actual}")


def build_draft() -> ProductDraft:
    """Valid form fields; the image must be uploaded through the real API."""
    def manual(value):
        return SourceField(value=value, source=FieldSource.MANUAL, confirmed=True)

    suffix = uuid4().hex[:12]
    draft = ProductDraft(
        title=manual("Blue Desktop Display Stand for Home and Office"),
        main_image_title=manual("Display Stand"), main_image_subtitle=manual("Desktop accessory"),
        core_keyword=manual("desktop display stand"),
        spu=manual(f"SMOKE-{suffix}"), category_id=manual("1"), brand_id=manual("0"),
        weight=manual(0.1), product_length=manual(80), product_width=manual(60), product_height=manual(90),
        skus=[SkuDraft(
            sku=manual(f"SKU-{suffix}"), sku_spec_name=manual("Blue"),
            spec_1=manual("color:Blue"), price=manual(19.99), stock=manual(10),
        )],
    )
    draft.listing.english_title = draft.title.model_copy()
    draft.listing.bullet_points = [
        manual(text) for text in (
            "Blue desktop display stand.", "For a home or office desktop.",
            "Made from PLA material.", "A display accessory for daily use.", "Includes one display stand.",
        )
    ]
    draft.listing.description = manual("A blue PLA display stand for a home or office desktop.")
    draft.listing.search_terms = manual("desktop display stand")
    return draft


def upload_image(base_url, product, client=None):
    path = f"/api/v1/products/{product['id']}/assets"
    if client is not None:
        response = client.post(path, data={"version": product["version"], "role": "main"},
                               files=[("files", ("smoke.png", sample_image(), "image/png"))])
        return response.status_code, response.json(), response.content
    boundary = f"smoke-{uuid4().hex}"
    parts = []
    for name, value in (("version", product["version"]), ("role", "main")):
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode())
    parts.extend([
        f'--{boundary}\r\nContent-Disposition: form-data; name="files"; filename="smoke.png"\r\nContent-Type: image/png\r\n\r\n'.encode(),
        sample_image(), f"\r\n--{boundary}--\r\n".encode(),
    ])
    return raw_request(base_url, "POST", path, b"".join(parts), {"Content-Type": f"multipart/form-data; boundary={boundary}"})


def verify_artifacts(call, batch_id, product_count):
    status, artifacts, _ = call("GET", f"/api/v1/batches/{batch_id}/artifacts")
    assert_status(status, 200, "artifact list")
    kinds = [item["kind"] for item in artifacts]
    assert kinds.count("batch_full_draft") == 1, kinds
    assert kinds.count("optimized_copy") == product_count, kinds
    workbook = next(item for item in artifacts if item["kind"] == "batch_full_draft")
    status, _, raw = call("GET", f"/api/v1/artifacts/{workbook['id']}/download")
    assert_status(status, 200, "artifact download")
    assert raw.startswith(b"PK"), "Download is not an XLSX package"
    status, blockers, _ = call("GET", f"/api/v1/batches/{batch_id}/blockers")
    assert_status(status, 200, "export validation blockers")
    assert isinstance(blockers, list), blockers
    return len(artifacts)


def run_smoke(base_url, client=None, drain=None, run_workers=False):
    def call(method, path, payload=None):
        return client_request(client, base_url, method, path, payload) if client else request(base_url, method, path, payload)

    status, health, _ = call("GET", "/health")
    assert_status(status, 200, "health")
    assert health["status"] == "ok"
    status, batch, _ = call("POST", "/api/v1/batches", {"name": "API smoke test"})
    assert_status(status, 201, "create batch")
    batch_id = batch["id"]
    status, created, _ = call("POST", f"/api/v1/batches/{batch_id}/products", build_draft().model_dump(mode="json"))
    assert_status(status, 201, "create product")
    product_id = created["id"]
    status, validation, _ = call("POST", f"/api/v1/batches/{batch_id}/validate")
    assert_status(status, 200, "negative validation")
    assert not validation["valid"] and any(item["code"] == "IMAGE_REQUIRED" for item in validation["issues"]), validation
    status, _, _ = call("POST", f"/api/v1/products/{product_id}/confirm")
    assert_status(status, 422, "invalid form cannot be confirmed")
    status, created, _ = upload_image(base_url, created, client)
    assert_status(status, 201, "upload image")
    updated = json.loads(json.dumps(created))
    updated["title"]["value"] = "Blue Desktop Display Stand for Everyday Home Use"
    updated["listing"]["english_title"]["value"] = updated["title"]["value"]
    status, _, _ = call("PATCH", f"/api/v1/products/{product_id}", {"version": 0, "draft": updated})
    assert_status(status, 422, "invalid version")
    status, _, _ = call("PATCH", f"/api/v1/products/{product_id}", {"version": created["version"], "draft": updated})
    assert_status(status, 200, "save")
    status, conflict, _ = call("PATCH", f"/api/v1/products/{product_id}", {"version": created["version"], "draft": updated})
    assert_status(status, 409, "stale version")
    assert conflict["detail"]["code"] == "VERSION_CONFLICT"
    status, validation, _ = call("POST", f"/api/v1/batches/{batch_id}/validate")
    assert_status(status, 200, "valid form")
    assert validation["valid"], validation
    status, _, _ = call("POST", f"/api/v1/products/{product_id}/confirm")
    assert_status(status, 200, "confirm")
    if drain or run_workers:
        status, _, _ = call("POST", f"/api/v1/batches/{batch_id}/run", {})
        assert_status(status, 202, "run")
        if drain:
            drain(product_id)
        deadline = time.monotonic() + (30 if drain else 1800)
        while True:
            status, detail, _ = call("GET", f"/api/v1/batches/{batch_id}")
            assert_status(status, 200, "batch detail")
            if detail["status"] in {"completed", "completed_with_blockers", "failed", "cancelled"}:
                break
            if time.monotonic() >= deadline:
                raise AssertionError("Worker smoke timed out")
            time.sleep(2)
        assert detail["status"] in {"completed", "completed_with_blockers"}, detail
        verify_artifacts(call, batch_id, 1)
    return {"ok": True, "batch_id": batch_id, "product_id": product_id, "offline": bool(drain)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--drain-local", action="store_true", help="Temporary PostgreSQL schema and storage; external calls disabled")
    mode.add_argument("--run-workers", action="store_true", help="Run live workers; external services and model charges may apply")
    args = parser.parse_args()
    with isolated_runtime() if args.drain_local else nullcontext((None, None)) as (client, drain):
        print(json.dumps(run_smoke(args.base_url.rstrip("/"), client, drain, args.run_workers), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
