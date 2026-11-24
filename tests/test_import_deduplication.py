"""Import duplicate checks must not read historical source files."""

import hashlib
import os
from datetime import datetime, timezone
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase, skipUnless
from unittest.mock import Mock, patch
from uuid import UUID, uuid4

from fastapi import HTTPException, UploadFile
from sqlalchemy import select, text
from sqlalchemy.dialects import postgresql

from app.api import import_routes, main
from app.db.models import ImportRecord
from app.db.session import get_db
from app.importers.deduplication import find_duplicate_import
from app.importers.service import import_content_sha256, import_fingerprint_sha256
from app.worker import actors
from scripts.smoke_support import isolated_runtime, sample_image


class ImportDigestTests(TestCase):
    def test_streamed_hash_matches_existing_format_for_file_and_unordered_group(self):
        payloads = [(".TXT", b"listing"), (".png", b"image" * 400000)]
        fingerprints = [(suffix, hashlib.sha256(data).digest()) for suffix, data in payloads]
        expected = hashlib.sha256(b"".join(sorted(
            suffix.lower().encode("ascii") + hashlib.sha256(data).digest()
            for suffix, data in payloads
        ))).hexdigest()
        self.assertEqual(import_fingerprint_sha256(fingerprints), expected)
        self.assertEqual(import_fingerprint_sha256(fingerprints[::-1]), expected)
        with TemporaryDirectory() as directory:
            root = Path(directory)
            for index, (suffix, data) in enumerate(payloads):
                (root / f"source-{index}{suffix}").write_bytes(data)
            with patch.object(Path, "read_bytes", side_effect=AssertionError("Use bounded reads")):
                self.assertEqual(import_content_sha256(root), expected)
                first = root / "source-0.TXT"
                self.assertEqual(import_content_sha256(first), import_fingerprint_sha256(fingerprints[:1]))

    def test_upload_hashes_while_writing_and_never_opens_history(self):
        with TemporaryDirectory() as directory:
            db = Mock()
            db.scalar.side_effect = [0, 0]
            db.scalars.return_value.all.return_value = []
            settings = SimpleNamespace(
                storage_root=Path(directory), max_batch_products=20, max_product_images=50,
                max_upload_bytes=10000000, max_image_pixels=100000,
            )
            data = b"listing" * 200000
            uploads = [UploadFile(BytesIO(data), filename="listing.txt")]
            with patch.object(import_routes, "_owned_batch", return_value=SimpleNamespace(status="draft")), patch.object(
                import_routes, "get_settings", return_value=settings,
            ), patch.object(import_routes.parse_import, "send") as send, patch.object(
                import_routes, "import_content_sha256", side_effect=AssertionError("No file rehashing"),
            ), patch.object(Path, "read_bytes", side_effect=AssertionError("No full file reads")):
                result = import_routes._enqueue_uploads(uuid4(), db, "test", uploads, "auto")
            self.assertEqual(result["status"], "pending")
            record = db.add.call_args.args[0]
            self.assertEqual(record.summary["content_sha256"], import_content_sha256(Path(record.storage_path)))
            send.assert_called_once_with(str(record.id))
            query = str(db.scalars.call_args.args[0].compile(dialect=postgresql.dialect()))
            self.assertIn("->>", query)
            self.assertIn("LIMIT", query)
            self.assertNotIn("storage_path =", query)

    def test_duplicate_upload_rolls_back_before_enqueue_and_removes_new_files(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            db = Mock()
            db.scalar.side_effect = [0, 0]
            db.scalars.return_value.all.return_value = [SimpleNamespace(storage_path="unreadable-history.zip")]
            settings = SimpleNamespace(
                storage_root=root, max_batch_products=20, max_upload_bytes=1000000,
            )
            with patch.object(import_routes, "_owned_batch", return_value=SimpleNamespace(status="draft")), patch.object(
                import_routes, "get_settings", return_value=settings,
            ), patch.object(import_routes.parse_import, "send") as send, patch.object(
                import_routes, "import_content_sha256", side_effect=AssertionError("No history reads"),
            ):
                with self.assertRaises(HTTPException) as error:
                    import_routes._enqueue_uploads(
                        uuid4(), db, "test", [UploadFile(BytesIO(b"same"), filename="input.txt")], "auto",
                    )
            self.assertEqual(error.exception.status_code, 409)
            db.rollback.assert_called_once()
            send.assert_not_called()
            self.assertEqual(list(root.rglob("source-*")), [])

    def test_worker_uses_saved_digest_and_stops_duplicate_before_processing(self):
        record = SimpleNamespace(
            id=uuid4(), batch_id=uuid4(), kind="product_processing", status="pending",
            storage_path="unreadable-current", summary={"content_sha256": "a" * 64},
            created_at=datetime.now(timezone.utc),
        )
        db = Mock()
        db.__enter__ = Mock(return_value=db)
        db.__exit__ = Mock(return_value=None)
        db.bind = None
        db.get.return_value = record
        db.scalar.return_value = record
        db.scalars.return_value.all.return_value = [SimpleNamespace(original_name="existing.png")]
        with patch.object(actors, "SessionLocal", return_value=db), patch.object(
            actors, "import_content_sha256", side_effect=AssertionError("No file rehashing"),
        ), patch.object(actors, "_prepare_uploaded_product") as prepare:
            actors.parse_import.fn(str(record.id))
        self.assertEqual(record.status, "failed")
        self.assertEqual(record.error_code, "DUPLICATE_IMPORT")
        prepare.assert_not_called()

    def test_worker_nonduplicate_uses_saved_digest_and_enters_processing(self):
        record = SimpleNamespace(
            id=uuid4(), batch_id=uuid4(), kind="product_processing", status="pending",
            storage_path="unreadable-current", summary={"content_sha256": "b" * 64},
            created_at=datetime.now(timezone.utc),
        )
        db = Mock()
        db.__enter__ = Mock(return_value=db)
        db.__exit__ = Mock(return_value=None)
        db.bind = None
        db.get.return_value = record
        db.scalar.return_value = record
        db.scalars.return_value.all.return_value = []
        with patch.object(actors, "SessionLocal", return_value=db), patch.object(
            actors, "import_content_sha256", side_effect=AssertionError("No file rehashing"),
        ), patch.object(actors, "_prepare_uploaded_product") as prepare:
            actors.parse_import.fn(str(record.id))
        prepare.assert_called_once_with(db, record, Path(record.storage_path), "b" * 64)

    def test_legacy_pending_worker_hashes_only_its_own_source(self):
        record = SimpleNamespace(
            id=uuid4(), batch_id=uuid4(), kind="product_processing", status="pending",
            storage_path="legacy-current", summary={}, created_at=datetime.now(timezone.utc),
        )
        db = Mock()
        db.__enter__ = Mock(return_value=db)
        db.__exit__ = Mock(return_value=None)
        db.bind = None
        db.get.return_value = record
        db.scalar.return_value = record
        db.scalars.return_value.all.return_value = []
        with patch.object(actors, "SessionLocal", return_value=db), patch.object(
            actors, "import_content_sha256", return_value="d" * 64,
        ) as digest, patch.object(actors, "_prepare_uploaded_product"):
            actors.parse_import.fn(str(record.id))
        digest.assert_called_once_with(Path(record.storage_path))
        self.assertEqual(record.summary["content_sha256"], "d" * 64)


@skipUnless(os.environ.get("RUN_POSTGRES_TESTS") == "1", "Set RUN_POSTGRES_TESTS=1 for isolated PostgreSQL tests")
class IndexedImportTests(TestCase):
    def test_twenty_new_products_enqueue_and_request_internal_duplicates_roll_back(self):
        with isolated_runtime() as (client, _drain):
            batch_id = client.post("/api/v1/batches", json={"name": "Batch upload"}).json()["id"]
            files = [("files", (f"item-{index}.zip", str(index).encode(), "application/zip")) for index in range(20)]
            with patch.object(
                import_routes, "import_content_sha256", side_effect=AssertionError("No file rehashing"),
            ):
                response = client.post(f"/api/v1/batches/{batch_id}/imports", files=files)
            self.assertEqual(response.status_code, 202, response.text)
            self.assertEqual(len(response.json()["import_ids"]), 20)
            self.assertEqual(import_routes.parse_import.send.call_count, 20)
            self.assertEqual(len(client.get(f"/api/v1/batches/{batch_id}/imports").json()), 20)
            other_batch = client.post("/api/v1/batches", json={"name": "Same request duplicate"}).json()["id"]
            send_count = import_routes.parse_import.send.call_count
            duplicate = client.post(
                f"/api/v1/batches/{other_batch}/imports",
                files=[("files", (name, b"duplicate", "application/zip")) for name in ("one.zip", "two.zip")],
            )
            self.assertEqual(duplicate.status_code, 409, duplicate.text)
            self.assertEqual(client.get(f"/api/v1/batches/{other_batch}/imports").json(), [])
            self.assertEqual(import_routes.parse_import.send.call_count, send_count)

    def test_index_lookup_scopes_and_upload_deduplication(self):
        with isolated_runtime() as (client, _drain):
            batch_id = client.post("/api/v1/batches", json={"name": "Digest lookup"}).json()["id"]
            other_batch = client.post("/api/v1/batches", json={"name": "Other batch"}).json()["id"]
            payload = sample_image()
            first = client.post(
                f"/api/v1/batches/{batch_id}/imports",
                files=[("files", ("first.png", payload, "image/png"))],
            )
            self.assertEqual(first.status_code, 202, first.text)
            duplicate = client.post(
                f"/api/v1/batches/{batch_id}/imports",
                files=[("files", ("renamed.png", payload, "image/png"))],
            )
            self.assertEqual(duplicate.status_code, 409, duplicate.text)
            # The same image in a different workflow or batch has a separate identity.
            for batch, endpoint in ((batch_id, "product-processing"), (other_batch, "imports")):
                response = client.post(
                    f"/api/v1/batches/{batch}/{endpoint}",
                    files=[("files", ("same.png", payload, "image/png"))],
                )
                self.assertEqual(response.status_code, 202, response.text)
            provider = main.app.dependency_overrides[get_db]()
            db = next(provider)
            try:
                record = db.get(ImportRecord, UUID(first.json()["import_ids"][0]))
                digest = record.summary["content_sha256"]
                record.status = "waiting_rate_limit"
                # The lookup is independent of the historical source's availability.
                record.storage_path = "/unavailable-history/source.png"
                db.commit()
                self.assertEqual(
                    find_duplicate_import(db, record.batch_id, digest, processing=False).id, record.id,
                )
                processing = find_duplicate_import(db, record.batch_id, digest, processing=True)
                self.assertIsNotNone(processing)
                self.assertNotEqual(processing.id, record.id)
                record.status = "failed"
                db.commit()
                self.assertIsNone(find_duplicate_import(db, record.batch_id, digest, processing=False))
                record.status = "completed"
                db.commit()
                db.execute(text("SET LOCAL enable_seqscan = off"))
                statement = select(ImportRecord.id).where(
                    ImportRecord.batch_id == record.batch_id,
                    ImportRecord.summary["content_sha256"].astext == digest,
                )
                sql = str(statement.compile(dialect=db.bind.dialect, compile_kwargs={"literal_binds": True}))
                plan = db.execute(text("EXPLAIN " + sql)).scalars().all()
                self.assertIn("ix_imports_batch_content_sha256", "\n".join(plan))
            finally:
                provider.close()

    def test_equal_timestamps_have_one_deterministic_duplicate_winner(self):
        with isolated_runtime() as (client, _drain):
            batch_id = UUID(client.post("/api/v1/batches", json={"name": "Concurrent duplicates"}).json()["id"])
            provider = main.app.dependency_overrides[get_db]()
            db = next(provider)
            try:
                created_at = datetime.now(timezone.utc)
                records = [
                    ImportRecord(
                        id=UUID(int=index), batch_id=batch_id, status="pending", kind="zip",
                        original_name=f"duplicate-{index}.zip", storage_path="/unavailable",
                        summary={"content_sha256": "c" * 64}, created_at=created_at,
                    )
                    for index in (1, 2)
                ]
                db.add_all(records)
                db.commit()
                self.assertIsNone(find_duplicate_import(
                    db, batch_id, "c" * 64, processing=False, before=records[0],
                ))
                self.assertEqual(find_duplicate_import(
                    db, batch_id, "c" * 64, processing=False, before=records[1],
                ).id, records[0].id)
            finally:
                provider.close()
