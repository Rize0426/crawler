"""Opt-in native PostgreSQL checks, isolated from the application's schema."""

import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase, skipUnless
from uuid import UUID, uuid4

from fastapi import HTTPException
from sqlalchemy import event, text

from app.api import main, route_support
from app.api.service import batch_detail
from app.db.session import get_db
from app.importers.service import import_content_sha256
from app.worker.locks import import_lock_key
from scripts.api_integration_smoke import build_draft
from scripts.smoke_support import isolated_runtime


@skipUnless(os.environ.get("RUN_POSTGRES_TESTS") == "1", "Set RUN_POSTGRES_TESTS=1 for isolated PostgreSQL tests")
class NativeReliabilityTests(TestCase):
    def test_api_lock_conflicts_with_worker_session_lock_until_release(self):
        with isolated_runtime(), TemporaryDirectory() as directory:
            provider = main.app.dependency_overrides[get_db]()
            db = next(provider)
            try:
                source = Path(directory) / "input.txt"
                source.write_text("test")
                record = SimpleNamespace(
                    batch_id=uuid4(), kind="txt", storage_path=str(source), status="cancelled",
                )
                key = import_lock_key(record.batch_id, record.kind, import_content_sha256(source))
                with db.get_bind().connect() as worker:
                    try:
                        worker.execute(text("SELECT pg_advisory_lock(:key)"), {"key": key})
                        worker.commit()
                        with self.assertRaises(HTTPException) as error:
                            route_support._try_lock_import_worker(db, record)
                        self.assertEqual(error.exception.status_code, 409)
                        db.rollback()
                    finally:
                        worker.execute(text("SELECT pg_advisory_unlock(:key)"), {"key": key})
                        worker.commit()
                    route_support._try_lock_import_worker(db, record)
                    db.rollback()
            finally:
                provider.close()

    def test_detail_asset_queries_are_constant_and_batch_pages_count_only_selected_rows(self):
        with isolated_runtime() as (client, _drain):
            ids = []
            for index in range(3):
                response = client.post("/api/v1/batches", json={"name": f"Page {index}"})
                self.assertEqual(response.status_code, 201)
                batch_id = response.json()["id"]
                ids.append(batch_id)
                for _ in range(index + 1):
                    response = client.post(
                        f"/api/v1/batches/{batch_id}/products", json=build_draft().model_dump(mode="json"),
                    )
                    self.assertEqual(response.status_code, 201)
            response = client.get("/api/v1/batches?limit=1&offset=1")
            self.assertEqual(response.status_code, 200)
            self.assertEqual(
                [(item["id"], item["product_count"], item["sku_count"]) for item in response.json()],
                [(ids[1], 2, 2)],
            )
            provider = main.app.dependency_overrides[get_db]()
            db = next(provider)
            statements = []

            def collect(_connection, _cursor, statement, _params, _context, _many):
                if statement.lstrip().upper().startswith("SELECT"):
                    statements.append(statement)

            engine = db.get_bind()
            event.listen(engine, "before_cursor_execute", collect)
            try:
                self.assertEqual(batch_detail(db, UUID(ids[2])).product_count, 3)
                self.assertEqual(len(statements), 3)
            finally:
                event.remove(engine, "before_cursor_execute", collect)
                provider.close()
