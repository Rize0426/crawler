"""Single-product asset upload/delete HTTP regressions, without a live database."""

from __future__ import annotations

import hashlib
import io
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from uuid import UUID, uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image

from app.api import product_routes as routes
from app.api import route_support
from app.api.dependencies import current_user_id
from app.db.session import get_db
from app.domain.contracts import AssetRole, InputAsset, ProductDraft


class AssetDb:
    def __init__(self, batch, record):
        self.batch = batch
        self.record = record
        self.commits = 0
        self.rollbacks = 0
        self.deleted = []

    def get(self, model, identifier):
        return self.record if model is routes.ProductRecord and identifier == self.record.id else None

    def scalar(self, statement):
        model = statement.column_descriptions[0]["entity"]
        if model is routes.BatchRecord:
            values = statement.compile().params
            return self.batch if values.get("owner_id_1") == self.batch.owner_id else None
        return self.record

    def delete(self, item):
        self.deleted.append(item)

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1


class ProductAssetTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.storage = Path(self.temp.name)
        self.settings = SimpleNamespace(
            storage_root=self.storage, max_product_images=50,
            max_upload_bytes=1024 * 1024, max_image_pixels=40_000_000,
        )
        self.batch = SimpleNamespace(id=uuid4(), owner_id="owner", status="draft", template_key="amazon-us-v1")
        draft = ProductDraft(batch_id=self.batch.id)
        draft.title.value = "Existing product title"
        self.original_path = self.storage / "import" / "main.png"
        self.original_path.parent.mkdir()
        self.original_path.write_bytes(self.image_bytes())
        self.asset = InputAsset(
            role=AssetRole.MAIN, path=str(self.original_path), filename="main.png",
            mime_type="image/png", width=18, height=24,
            sha256=hashlib.sha256(self.original_path.read_bytes()).hexdigest(), position=7,
        )
        draft.assets.append(self.asset)
        self.record = SimpleNamespace(
            id=draft.id, batch_id=self.batch.id, version=1, status="draft",
            draft=draft.model_dump(mode="json"), assets=[], skus=[],
        )
        self.db = AssetDb(self.batch, self.record)
        app = FastAPI()
        app.include_router(routes.router)
        app.dependency_overrides[get_db] = lambda: self.db
        app.dependency_overrides[current_user_id] = lambda: "owner"
        self.app = app
        self.client = TestClient(app)
        self.addCleanup(self.client.close)
        settings_patch = patch.object(routes, "get_settings", return_value=self.settings)
        settings_patch.start()
        self.addCleanup(settings_patch.stop)
        support_settings_patch = patch.object(route_support, "get_settings", return_value=self.settings)
        support_settings_patch.start()
        self.addCleanup(support_settings_patch.stop)
        self.upload_url = f"/api/v1/products/{draft.id}/assets"

    @staticmethod
    def image_bytes(format="PNG"):
        buffer = io.BytesIO()
        Image.new("RGB", (18, 24), "green").save(buffer, format=format)
        return buffer.getvalue()

    def upload(self, *, version=1, role="detail", files=None):
        return self.client.post(self.upload_url, data={"version": version, "role": role}, files=files or [
            ("files", ("new.png", self.image_bytes(), "image/png")),
        ])

    def delete(self, asset_id=None, version=1):
        return self.client.delete(f"{self.upload_url}/{asset_id or self.asset.id}?version={version}")

    def assert_original_unchanged(self):
        self.assertEqual(self.record.version, 1)
        self.assertEqual(len(self.record.draft["assets"]), 1)
        self.assertEqual(self.record.draft["assets"][0]["id"], str(self.asset.id))
        self.assertEqual(self.db.commits, 0)
        self.assertEqual(list(self.storage.glob("batches/**/*.png")), [])

    def test_upload_joins_existing_product_and_can_be_saved_then_deleted(self):
        response = self.upload(files=[
            ("files", ("../../new.png", self.image_bytes(), "image/png")),
            ("files", ("photo.jpg", self.image_bytes("JPEG"), "image/jpeg")),
        ])
        self.assertEqual(response.status_code, 201, response.text)
        result = response.json()
        self.assertEqual(result["id"], str(self.record.id))
        self.assertEqual(result["title"]["value"], "Existing product title")
        self.assertEqual(result["version"], 2)
        self.assertEqual([asset["position"] for asset in result["assets"]], [7, 8, 9])
        self.assertEqual([asset["role"] for asset in result["assets"]], ["main", "detail", "detail"])
        self.assertEqual(result["assets"][1]["filename"], "new.png")
        self.assertEqual((result["assets"][1]["width"], result["assets"][1]["height"]), (18, 24))
        for asset in result["assets"][1:]:
            path = Path(asset["path"])
            self.assertTrue(path.is_relative_to(self.storage.resolve()))
            self.assertEqual(asset["sha256"], hashlib.sha256(path.read_bytes()).hexdigest())

        result["title"]["value"] = "User-edited title"
        saved = self.client.patch(f"/api/v1/products/{self.record.id}", json={"version": 2, "draft": result})
        self.assertEqual(saved.status_code, 200, saved.text)
        removed = self.delete(UUID(result["assets"][1]["id"]), version=3)
        self.assertEqual(removed.status_code, 200, removed.text)
        self.assertEqual(removed.json()["version"], 4)
        self.assertEqual(removed.json()["title"]["value"], "User-edited title")
        self.assertEqual(len(removed.json()["assets"]), 2)
        self.assertEqual(len(self.record.assets), 2)

    def test_main_upload_preserves_exactly_one_main(self):
        response = self.upload(role="main", files=[
            ("files", ("new.png", self.image_bytes(), "image/png")),
            ("files", ("extra.png", self.image_bytes(), "image/png")),
        ])
        self.assertEqual(response.status_code, 201, response.text)
        self.assertEqual([asset["role"] for asset in response.json()["assets"]], ["other", "main", "other"])

    def test_invalid_second_image_rolls_back_entire_upload(self):
        response = self.upload(files=[
            ("files", ("valid.png", self.image_bytes(), "image/png")),
            ("files", ("broken.png", b"not an image", "image/png")),
        ])
        self.assertEqual(response.status_code, 422)
        self.assertEqual(self.db.rollbacks, 1)
        self.assert_original_unchanged()

    def test_limits_and_actual_image_format_are_enforced(self):
        cases = [
            ("max_product_images", 1, self.image_bytes()),
            ("max_upload_bytes", 10, self.image_bytes()),
            ("max_image_pixels", 100, self.image_bytes()),
            ("max_product_images", 50, self.image_bytes("GIF")),
        ]
        for setting, value, payload in cases:
            with self.subTest(setting=setting, value=value):
                previous = getattr(self.settings, setting)
                setattr(self.settings, setting, value)
                response = self.upload(files=[("files", ("fake.png", payload, "image/png"))])
                setattr(self.settings, setting, previous)
                self.assertEqual(response.status_code, 422, response.text)
                self.assert_original_unchanged()

    def test_running_stale_and_foreign_edits_are_rejected(self):
        for operation in (self.upload, self.delete):
            for status in ("queued", "running"):
                self.batch.status = status
                self.assertEqual(operation().status_code, 409)
                self.assert_original_unchanged()
            self.batch.status = "draft"
            self.record.status = "generating_images"
            self.assertEqual(operation().status_code, 409)
            self.record.status = "draft"
            self.assertEqual(operation(version=2).status_code, 409)
            self.app.dependency_overrides[current_user_id] = lambda: "another-owner"
            self.assertEqual(operation().status_code, 404)
            self.app.dependency_overrides[current_user_id] = lambda: "owner"
            self.assert_original_unchanged()

    def test_delete_is_scoped_and_source_image_is_preserved(self):
        self.assertEqual(self.delete(uuid4()).status_code, 404)
        self.assert_original_unchanged()
        response = self.delete()
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["assets"], [])
        self.assertEqual(self.record.assets, [])
        self.assertTrue(self.original_path.exists())


if __name__ == "__main__":
    unittest.main()
