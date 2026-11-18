"""20-product capacity baseline in an isolated offline PostgreSQL schema."""

import argparse
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.api_integration_smoke import assert_status, build_draft, upload_image, verify_artifacts
from scripts.smoke_support import client_request, isolated_runtime


def run_capacity(client, drain):
    def call(method, path, payload=None):
        return client_request(client, "", method, path, payload)

    status, batch, _ = call("POST", "/api/v1/batches", {"name": "Offline capacity smoke"})
    assert_status(status, 201, "create capacity batch")
    batch_id = batch["id"]
    product_ids = []
    for index in range(20):
        status, product, _ = call("POST", f"/api/v1/batches/{batch_id}/products", build_draft().model_dump(mode="json"))
        assert_status(status, 201, f"create product {index + 1}")
        status, product, _ = upload_image("", product, client)
        assert_status(status, 201, "upload image")
        product_ids.append(product["id"])
    status, _, _ = call("POST", f"/api/v1/batches/{batch_id}/products", build_draft().model_dump(mode="json"))
    assert_status(status, 422, "21st product exceeds capacity")
    status, detail, _ = call("GET", f"/api/v1/batches/{batch_id}")
    assert_status(status, 200, "capacity counts")
    assert (detail["product_count"], detail["sku_count"]) == (20, 20), detail
    for product_id in product_ids:
        status, _, _ = call("POST", f"/api/v1/products/{product_id}/confirm")
        assert_status(status, 200, "confirm product")
    status, _, _ = call("POST", f"/api/v1/batches/{batch_id}/run", {})
    assert_status(status, 202, "run capacity batch")
    for product_id in product_ids:
        drain(product_id)
    status, detail, _ = call("GET", f"/api/v1/batches/{batch_id}")
    assert_status(status, 200, "capacity results")
    assert detail["status"] in {"completed", "completed_with_blockers"}, detail
    assert all(product["status"] in {"completed", "completed_with_blockers"} for product in detail["products"]), detail
    count = verify_artifacts(call, batch_id, 20)
    return {"ok": True, "offline": True, "product_count": 20, "sku_count": 20, "artifact_count": count}


def main():
    argparse.ArgumentParser(description=__doc__).parse_args()
    with isolated_runtime() as (client, drain):
        print(json.dumps(run_capacity(client, drain), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
