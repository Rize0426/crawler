"""幂等重试与原子文件发布的聚焦回归测试。"""

from __future__ import annotations

import tempfile
import unittest
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from uuid import uuid4
from urllib.error import HTTPError

from app.http_client import http_json
from app.io_utils import atomic_output_path, save_json
from app.api import routes as api_routes
from app.api import batch_workflow_routes as workflow_api
from app.api import route_support
from app.db.models import ArtifactRecord, JobAttemptRecord, ManagedFileRecord, ProductRecord


class HttpIdempotencyTests(unittest.TestCase):
    def test_post_retry_reuses_idempotency_key_and_retry_after(self) -> None:
        error = HTTPError(
            "https://example.test/v1/responses", 503, "unavailable",
            {"Retry-After": "7"}, BytesIO(b"busy"),
        )
        response = MagicMock()
        response.__enter__.return_value.read.return_value = b'{"ok": true}'
        with patch("app.http_client.urlopen", side_effect=[error, response]) as request, patch(
            "app.http_client.time.sleep",
        ) as sleep:
            result = http_json(
                "https://example.test/v1/responses",
                payload={"input": "test"}, retries=1, idempotency_key="stable-request",
            )

        self.assertEqual(result, {"ok": True})
        keys = [call.args[0].get_header("Idempotency-key") for call in request.call_args_list]
        self.assertEqual(keys, ["stable-request", "stable-request"])
        sleep.assert_called_once_with(7.0)


class AtomicOutputTests(unittest.TestCase):
    def test_failed_write_keeps_previous_file_and_cleans_temporary(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "state.json"
            target.write_text("old", encoding="utf-8")
            with self.assertRaisesRegex(RuntimeError, "interrupted"):
                with atomic_output_path(target) as temporary:
                    temporary.write_text("partial", encoding="utf-8")
                    raise RuntimeError("interrupted")

            self.assertEqual(target.read_text(encoding="utf-8"), "old")
            self.assertEqual(list(target.parent.glob(".*.tmp.json")), [])

    def test_save_json_atomically_replaces_complete_document(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "state.json"
            save_json(target, {"status": "completed", "中文": True})
            self.assertIn('"status": "completed"', target.read_text(encoding="utf-8"))
            self.assertEqual(list(target.parent.glob(".*.tmp.json")), [])

    def test_missing_managed_directory_never_deletes_its_parent(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            storage_root = Path(directory)
            missing = storage_root / "batches" / "missing-batch"
            missing.parent.mkdir(parents=True)
            sibling = missing.parent / "keep.txt"
            sibling.write_text("keep", encoding="utf-8")
            with patch.object(
                route_support, "get_settings", return_value=type("Settings", (), {"storage_root": storage_root})(),
            ), patch.object(api_routes.shutil, "rmtree") as remove:
                api_routes._remove_storage_path(missing)

            remove.assert_not_called()
            self.assertEqual(sibling.read_text(encoding="utf-8"), "keep")

    def test_batch_delete_restores_directory_when_database_commit_fails(self) -> None:
        class EmptyRows:
            def all(self):
                return []

        class FailingDb:
            def __init__(self, batch):
                self.batch = batch
                self.rolled_back = False

            def scalar(self, _statement, _params=None):
                return self.batch

            def scalars(self, _statement):
                return EmptyRows()

            def get_bind(self):
                return SimpleNamespace(dialect=SimpleNamespace(name="sqlite"))

            def delete(self, _record):
                return None

            def commit(self):
                raise RuntimeError("database unavailable")

            def rollback(self):
                self.rolled_back = True

        with tempfile.TemporaryDirectory() as directory:
            storage_root = Path(directory)
            batch_id = uuid4()
            task_dir = storage_root / "batches" / str(batch_id)
            task_dir.mkdir(parents=True)
            artifact = task_dir / "artifact.txt"
            artifact.write_text("keep", encoding="utf-8")
            db = FailingDb(SimpleNamespace(id=batch_id, owner_id="test-user"))
            with patch.object(
                workflow_api, "get_settings", return_value=SimpleNamespace(storage_root=storage_root),
            ), patch.object(
                route_support, "get_settings", return_value=SimpleNamespace(storage_root=storage_root),
            ), self.assertRaisesRegex(RuntimeError, "database unavailable"):
                workflow_api.delete_batch(batch_id, db, "test-user")

            self.assertTrue(db.rolled_back)
            self.assertEqual(artifact.read_text(encoding="utf-8"), "keep")
            self.assertFalse((storage_root / "batches" / ".deleted" / str(batch_id)).exists())


class DatabaseIdempotencyTests(unittest.TestCase):
    def test_attempt_and_logical_upserts_have_database_uniques(self) -> None:
        attempt_constraints = {item.name for item in JobAttemptRecord.__table__.constraints}
        product_constraints = {item.name for item in ProductRecord.__table__.constraints}
        artifact_indexes = {item.name for item in ArtifactRecord.__table__.indexes}
        managed_indexes = {item.name for item in ManagedFileRecord.__table__.indexes}

        self.assertIn("uq_job_attempts_step_attempt", attempt_constraints)
        self.assertIn("uq_products_batch_input_hash", product_constraints)
        self.assertTrue({
            "uq_artifacts_batch_kind", "uq_artifacts_product_kind",
        }.issubset(artifact_indexes))
        self.assertTrue({
            "uq_managed_files_job_kind_without_slot", "uq_managed_files_job_kind_slot",
        }.issubset(managed_indexes))


if __name__ == "__main__":
    unittest.main()
