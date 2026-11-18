"""Regression checks for lock identities, streams and independent recovery."""

import asyncio
import tempfile
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import Mock, patch
from uuid import uuid4

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from app.api import operations, route_support, single_image_routes
from app.worker.locks import import_lock_key
from app.api import batch_list_routes
from app.api.dependencies import current_user_id
from app.db.session import get_db


class ImportLockTests(TestCase):
    def test_api_uses_worker_lock_identity_and_rejects_busy_worker(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "input.zip"
            source.write_bytes(b"test")
            record = SimpleNamespace(
                batch_id=uuid4(), kind="product_processing", storage_path=str(source), status="cancelled",
            )
            db = Mock()
            db.get_bind.return_value.dialect.name = "postgresql"
            db.scalar.return_value = False
            with patch.object(route_support, "import_content_sha256", return_value="a" * 64):
                with self.assertRaises(HTTPException) as error:
                    route_support._try_lock_import_worker(db, record)
            self.assertEqual(error.exception.status_code, 409)
            self.assertEqual(
                db.scalar.call_args.args[1]["key"],
                import_lock_key(record.batch_id, record.kind, "a" * 64),
            )

    def test_lock_scope_separates_batches_and_processing_from_imports(self):
        batch = uuid4()
        digest = "b" * 64
        key = import_lock_key(batch, "zip", digest)
        self.assertEqual(key, import_lock_key(batch, "txt", digest))
        self.assertNotEqual(key, import_lock_key(batch, "product_processing", digest))
        self.assertNotEqual(key, import_lock_key(uuid4(), "zip", digest))


class SingleImageStreamTests(IsolatedAsyncioTestCase):
    async def test_stream_releases_connection_deduplicates_and_avoids_event_loop_db_work(self):
        state = {"busy": False, "reads": 0}
        loop_thread = threading.get_ident()

        def owned(*_args):
            self.assertNotEqual(threading.get_ident(), loop_thread)
            state["busy"] = True
            return SimpleNamespace(status="completed" if state["reads"] >= 2 else "generating")

        def snapshot(*_args):
            state["reads"] += 1
            return SimpleNamespace(model_dump_json=lambda: str(min(state["reads"], 2)))

        async def wait(_seconds):
            self.assertFalse(state["busy"])

        db = SimpleNamespace(
            rollback=lambda: state.update(busy=False), expire_all=lambda: None,
        )
        with patch.object(single_image_routes, "_owned_single_job", side_effect=owned), patch.object(
            single_image_routes, "_single_job_response", side_effect=snapshot,
        ), patch.object(single_image_routes.asyncio, "sleep", side_effect=wait):
            response = await single_image_routes.single_image_events(uuid4(), db, "owner")
            self.assertFalse(state["busy"])
            self.assertIn("data: 1", await anext(response.body_iterator))
            self.assertFalse(state["busy"])
            self.assertIn("data: 2", await anext(response.body_iterator))
            self.assertFalse(state["busy"])
            with self.assertRaises(StopAsyncIteration):
                await anext(response.body_iterator)
            self.assertFalse(state["busy"])

    async def test_failed_snapshot_still_releases_connection(self):
        db = Mock()
        with patch.object(single_image_routes, "_owned_single_job"), patch.object(
            single_image_routes, "_single_job_response", side_effect=RuntimeError("read failed"),
        ):
            response = await single_image_routes.single_image_events(uuid4(), db, "owner")
            with self.assertRaisesRegex(RuntimeError, "read failed"):
                await anext(response.body_iterator)
        self.assertEqual(db.rollback.call_count, 2)


class RecoveryClockTests(IsolatedAsyncioTestCase):
    async def test_clock_survives_queue_outage_and_stops_cleanly(self):
        stop = asyncio.Event()
        state = {}
        calls = []
        loop = asyncio.get_running_loop()

        def scan():
            calls.append(1)
            if len(calls) == 1:
                raise ConnectionError("redis unavailable")
            loop.call_soon_threadsafe(stop.set)
            return True

        await operations.recovery_watchdog(scan, state, stop, interval=0.001)
        self.assertEqual(len(calls), 2)
        self.assertIsNotNone(state["last_success_at"])
        self.assertIsNone(state["error"])


class ReadinessTests(TestCase):
    def test_failed_dependency_is_reported_without_leaking_connection_details(self):
        with patch.object(operations, "engine") as engine, patch.object(operations.Redis, "from_url") as redis:
            engine.connect.side_effect = RuntimeError("password=private")
            redis.return_value.__enter__.return_value.ping.return_value = True
            self.assertEqual(operations.dependency_readiness(), {"database": False, "redis": True})


class BoundedListTests(TestCase):
    def test_http_rejects_unbounded_or_negative_pages_before_querying(self):
        application = FastAPI()
        application.include_router(single_image_routes.router)
        application.include_router(batch_list_routes.router)
        db = Mock()
        application.dependency_overrides[get_db] = lambda: db
        application.dependency_overrides[current_user_id] = lambda: "owner"
        with TestClient(application) as client:
            for endpoint in ("batches", "single-image-jobs"):
                for query in ("limit=201", "limit=0", "offset=-1"):
                    self.assertEqual(client.get(f"/api/v1/{endpoint}?{query}").status_code, 422)
        db.scalars.assert_not_called()
        db.execute.assert_not_called()

    def test_single_image_page_uses_only_two_owner_scoped_queries(self):
        jobs = [SimpleNamespace(id=uuid4()) for _ in range(4)]
        files = [SimpleNamespace(single_image_job_id=job.id) for job in jobs]
        db = Mock()
        db.scalars.side_effect = [SimpleNamespace(all=lambda: jobs), SimpleNamespace(all=lambda: files)]
        with patch.object(single_image_routes, "_single_job_response", side_effect=lambda _db, job, **_kw: job):
            self.assertEqual(single_image_routes.list_single_image_jobs(db, "owner", 4, 8), jobs)
        self.assertEqual(db.scalars.call_count, 2)
        job_query = db.scalars.call_args_list[0].args[0]
        self.assertEqual(job_query.compile().params["param_1"], 4)
        self.assertEqual(job_query.compile().params["param_2"], 8)
        self.assertIn("single_image_jobs.owner_id", str(job_query))
        self.assertIn("managed_files.owner_id", str(db.scalars.call_args_list[1].args[0]))
