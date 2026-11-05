"""Regression coverage for truncated transfers, dispatch claims and stage recovery."""

from __future__ import annotations

import base64
import tempfile
import threading
import unittest
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from http.client import IncompleteRead, RemoteDisconnected
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError, URLError
from uuid import uuid4

from PIL import Image

from app import http_client
from app.db.models import BatchRecord, JobAttemptRecord, PipelineStepRecord, ProductRecord
from app.domain.contracts import ProductDraft, ProductStatus, StepStatus
from app.generation import images, rate_limit
from app.product_sources import ProductSourceKind
from app.vision import reference_download
from app.vision.contracts import ExternalReferenceUnavailable, VisionRateLimited
from app.worker import actors, dispatch


def response(payload: bytes) -> MagicMock:
    result = MagicMock()
    result.__enter__.return_value.read.return_value = payload
    result.__enter__.return_value.read1.side_effect = [payload, b""]
    return result


def image_bytes(size=(300, 300), color="blue") -> bytes:
    stream = BytesIO()
    Image.new("RGB", size, color).save(stream, format="JPEG")
    return stream.getvalue()


class TransferRetryTests(unittest.TestCase):
    def test_image_timeout_is_configurable_and_clamped(self) -> None:
        self.assertEqual(images.image_generation_timeout({}), 120)
        self.assertEqual(images.image_generation_timeout({"AIHUB_IMAGE_TIMEOUT": "45"}), 45)
        self.assertEqual(images.image_generation_timeout({"AIHUB_IMAGE_TIMEOUT": "1"}), 15)
        self.assertEqual(images.image_generation_timeout({"AIHUB_IMAGE_TIMEOUT": "9999"}), 900)

    def test_cancelled_image_task_does_not_start_an_upstream_request(self) -> None:
        from app.generation.rate_limit import ImageGenerationCancelled

        config = {
            "AIHUB_IMAGE_BASE_URL": "https://example.test/v1", "AIHUB_IMAGE_API_KEY": "test",
            "AIHUB_TEXT_MODEL": "text", "AIHUB_IMAGE_MODEL": "image",
        }
        with tempfile.TemporaryDirectory() as directory:
            seed = Path(directory) / "seed.jpg"
            seed.write_bytes(image_bytes())
            with patch.object(images, "http_multipart_json") as request, self.assertRaises(ImageGenerationCancelled):
                images.generate_product_main_image(
                    config, "prompt", Path(directory) / "out.jpg", seed, cancel_check=lambda: True,
                )
        request.assert_not_called()

    def test_image_uploads_are_compressed_reused_and_cleaned(self) -> None:
        config = {
            "AIHUB_IMAGE_BASE_URL": "https://example.test/v1", "AIHUB_IMAGE_API_KEY": "test",
            "AIHUB_TEXT_MODEL": "text", "AIHUB_IMAGE_MODEL": "image",
        }
        encoded = base64.b64encode(image_bytes()).decode()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            main = root / "main.png"
            reference = root / "reference.png"
            Image.effect_noise((2400, 1200), 100).convert("RGB").save(main, format="PNG")
            Image.effect_noise((1200, 1800), 100).convert("RGB").save(reference, format="PNG")
            seen_paths: list[tuple[Path, ...]] = []
            seen_sizes: list[tuple[tuple[int, int], ...]] = []

            def request(*_args, **kwargs):
                paths = tuple(path for _field, path in kwargs["files"])
                seen_paths.append(paths)
                sizes = []
                for path in paths:
                    self.assertTrue(path.is_file())
                    self.assertEqual(path.suffix, ".jpg")
                    with Image.open(path) as upload:
                        sizes.append(upload.size)
                seen_sizes.append(tuple(sizes))
                if len(seen_paths) == 1:
                    raise TimeoutError("read timed out")
                return {"data": [{"b64_json": encoded}]}

            with patch.object(images, "http_multipart_json", side_effect=request), patch.object(
                images.time, "sleep",
            ):
                result = images.generate_detail_image(
                    config, "prompt", root / "result.jpg", [main, reference],
                    external_reference_paths=[reference],
                )

            self.assertTrue(result["ok"])
            self.assertEqual(len(seen_paths), 2)
            self.assertEqual(seen_paths[0], seen_paths[1])
            self.assertEqual(seen_sizes[0], ((1280, 640), (683, 1024)))
            self.assertTrue(all(not path.exists() for path in seen_paths[0]))
            audit = result["upload_audit"]
            self.assertLess(audit["upload_total_bytes"], audit["original_total_bytes"])
            self.assertEqual(audit["files"][0]["role"], "input_main")
            self.assertEqual(audit["files"][1]["role"], "layout_reference")

    def test_failed_image_uploads_are_cleaned(self) -> None:
        config = {
            "AIHUB_IMAGE_BASE_URL": "https://example.test/v1", "AIHUB_IMAGE_API_KEY": "test",
            "AIHUB_TEXT_MODEL": "text", "AIHUB_IMAGE_MODEL": "image",
            "AIHUB_IMAGE_RETRIES": "0",
        }
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.png"
            Image.new("RGBA", (1600, 800), (0, 0, 255, 128)).save(source)
            seen_paths: list[Path] = []

            def request(*_args, **kwargs):
                seen_paths.extend(path for _field, path in kwargs["files"])
                raise TimeoutError("read timed out")

            with patch.object(images, "http_multipart_json", side_effect=request):
                result = images.generate_product_main_image(
                    config, "prompt", root / "result.jpg", source,
                )

            self.assertFalse(result["ok"])
            self.assertTrue(seen_paths)
            self.assertTrue(all(not path.exists() for path in seen_paths))

    def test_http_truncated_responses_retry_with_same_key(self) -> None:
        for multipart in (False, True):
            with self.subTest(multipart=multipart), patch.object(
                http_client, "urlopen", side_effect=[
                    IncompleteRead(b"partial"),
                    response(b'{"ok": true}'),
                ],
            ) as request, patch.object(http_client.time, "sleep"):
                options = {"retries": 1, "idempotency_key": "stable-key"}
                if multipart:
                    result = http_client.http_multipart_json(
                        "https://example.test/edits", fields={}, files=[], api_key="test", **options,
                    )
                else:
                    result = http_client.http_json("https://example.test/responses", payload={}, **options)
                self.assertTrue(result["ok"])
                self.assertEqual(request.call_count, 2)
                self.assertEqual(
                    [call.args[0].get_header("Idempotency-key") for call in request.call_args_list],
                    ["stable-key", "stable-key"],
                )

    def test_http_404_preserves_only_explicit_upstream_model_error_code(self) -> None:
        for multipart in (False, True):
            for body, code in (
                (b'{"detail":"Not Found"}', None),
                (b'{"error":{"code":"model_not_found","message":"missing"}}', "model_not_found"),
                (b'{"code":"channel_unavailable"}', "channel_unavailable"),
                (b'{"error":{"code":404}}', None),
                (b'<html>Not Found</html>', None),
            ):
                with self.subTest(multipart=multipart, body=body), patch.object(
                    http_client, "urlopen", side_effect=HTTPError(
                        "https://example.test/v1/images/edits", 404, "Not Found", {}, BytesIO(body),
                    ),
                ) as request:
                    with self.assertRaises(http_client.HttpRequestError) as caught:
                        if multipart:
                            http_client.http_multipart_json(
                                "https://example.test/v1/images/edits", fields={}, files=[], api_key="test", retries=0,
                            )
                        else:
                            http_client.http_json("https://example.test/v1/responses", retries=0)
                    self.assertEqual(caught.exception.status_code, 404)
                    self.assertEqual(caught.exception.upstream_error_code, code)
                    request.assert_called_once()

    def test_html_response_reports_endpoint_without_leaking_body_or_retrying(self) -> None:
        for multipart in (False, True):
            with self.subTest(multipart=multipart):
                fake = response(b"<!doctype html><html>secret-upstream-body</html>")
                fake.__enter__.return_value.status = 200
                fake.__enter__.return_value.headers = {"Content-Type": "text/html; charset=utf-8"}
                with patch.object(http_client, "urlopen", return_value=fake) as request:
                    with self.assertRaises(ValueError) as error:
                        if multipart:
                            http_client.http_multipart_json(
                                "https://example.test/images/edits", fields={}, files=[], api_key="test-secret",
                            )
                        else:
                            http_client.http_json("https://example.test/responses", payload={}, api_key="test-secret")
                message = str(error.exception)
                self.assertIn("网页 HTML", message)
                self.assertIn("HTTP 200", message)
                self.assertIn("/images/edits" if multipart else "/responses", message)
                self.assertNotIn("secret-upstream-body", message)
                self.assertNotIn("test-secret", message)
                request.assert_called_once()

    def test_image_timeout_then_truncated_read_succeeds_on_third_attempt(self) -> None:
        config = {
            "AIHUB_IMAGE_BASE_URL": "https://example.test/v1", "AIHUB_IMAGE_API_KEY": "test",
            "AIHUB_TEXT_MODEL": "text", "AIHUB_IMAGE_MODEL": "image",
        }
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            seed = root / "seed.jpg"
            seed.write_bytes(image_bytes())
            gate = MagicMock()

            def backoff(_delay):
                self.assertGreaterEqual(gate.__exit__.call_count, 1)

            with patch.object(images, "image_request_slot", return_value=gate), patch.object(
                images, "http_multipart_json", side_effect=[
                    TimeoutError("read timed out"), IncompleteRead(b"partial"),
                    {"data": [{"b64_json": base64.b64encode(image_bytes(size=(300, 300), color="white")).decode()}]},
                ],
            ) as request, patch.object(images.time, "sleep", side_effect=backoff):
                result = images.generate_product_main_image(
                    config, "prompt", root / "result.jpg", seed, request_idempotency_key="slot-key",
                )
            self.assertTrue(result["ok"])
            self.assertEqual(result["attempts"], 3)
            self.assertEqual([call.kwargs["idempotency_key"] for call in request.call_args_list], ["slot-key"] * 3)
            self.assertEqual(gate.__exit__.call_count, 3)

            with patch.object(images, "image_request_slot", side_effect=VisionRateLimited("busy")), patch.object(
                images, "http_multipart_json",
            ) as request, self.assertRaises(VisionRateLimited):
                images.generate_product_main_image(config, "prompt", root / "other.jpg", seed)
            request.assert_not_called()

    def test_reference_network_failure_retries_but_validation_and_404_do_not(self) -> None:
        candidate = {"id": "item", "image_urls": ["https://example.test/main.jpg"]}
        scenarios = [
            ([URLError("TLS EOF"), IncompleteRead(b"part"), response(image_bytes())], 3, 1),
            ([RemoteDisconnected("closed")] * 3, 3, 0),
            ([response(image_bytes((100, 100)))], 1, 0),
            ([response(b"invalid image")], 1, 0),
            ([HTTPError("https://example.test/a", 404, "missing", {}, BytesIO())], 1, 0),
            ([HTTPError("https://example.test/a", 503, "busy", {"Retry-After": "7"}, BytesIO()),
              response(image_bytes())], 2, 1),
        ]
        for failures, calls, accepted in scenarios:
            with self.subTest(calls=calls, accepted=accepted), tempfile.TemporaryDirectory() as directory, patch.object(
                reference_download, "urlopen", side_effect=failures,
            ) as request, patch.object(reference_download.time, "sleep") as sleep:
                result = reference_download.download_single_reference_candidate(
                    candidate, Path(directory), source_kind=ProductSourceKind.AMAZON,
                )
                self.assertEqual(request.call_count, calls)
                self.assertEqual(len(result["downloaded"]), accepted)
                self.assertEqual(sleep.call_count, calls - 1)
                if isinstance(failures[0], HTTPError) and failures[0].code == 503:
                    sleep.assert_called_once_with(7)


class ImageConcurrencyTests(unittest.TestCase):
    def test_shared_image_circuit_opens_after_configured_failure_threshold(self) -> None:
        client = MagicMock()
        client.incr.side_effect = [1, 2]
        client.exists.return_value = 1
        settings = SimpleNamespace(
            redis_url="redis://example", image_circuit_failure_threshold=2,
            image_circuit_cooldown_seconds=45,
        )
        with patch.object(rate_limit, "get_settings", return_value=settings), patch(
            "redis.Redis.from_url", return_value=client,
        ):
            rate_limit.record_image_service_failure()
            rate_limit.record_image_service_failure()
            self.assertTrue(rate_limit.image_service_circuit_open())
        client.set.assert_called_once_with("crawler:image-circuit:open", "1", ex=45)

    def test_redis_and_local_fallback_serialize_requests_and_release_after_error(self) -> None:
        for fallback in (False, True):
            with self.subTest(fallback=fallback):
                client = MagicMock()
                held = {}
                lock = threading.Lock()
                first_entered = threading.Event()
                second_waiting = threading.Event()
                second_entered = threading.Event()
                release_first = threading.Event()
                errors = []

                def acquire(key, token, **_kwargs):
                    with lock:
                        if key in held:
                            second_waiting.set()
                            return False
                        held[key] = token
                        return True

                def release(_script, _count, key, token):
                    with lock:
                        if held.get(key) == token:
                            held.pop(key)

                client.set.side_effect = acquire
                client.eval.side_effect = release

                def first():
                    try:
                        with rate_limit.image_request_slot(timeout=1):
                            first_entered.set()
                            release_first.wait(3)
                            raise ValueError("test failure")
                    except ValueError:
                        pass
                    except BaseException as error:
                        errors.append(error)

                def second():
                    try:
                        with rate_limit.image_request_slot(timeout=1):
                            second_entered.set()
                    except BaseException as error:
                        errors.append(error)

                with patch.object(rate_limit, "get_settings", return_value=SimpleNamespace(
                    redis_url="redis://example", image_generation_concurrency=1,
                )), patch("redis.Redis.from_url", **(
                    {"side_effect": OSError("offline")} if fallback else {"return_value": client}
                )):
                    threads = [threading.Thread(target=first), threading.Thread(target=second)]
                    threads[0].start()
                    try:
                        self.assertTrue(first_entered.wait(2))
                        threads[1].start()
                        if not fallback:
                            self.assertTrue(second_waiting.wait(2))
                        self.assertFalse(second_entered.wait(0.1))
                    finally:
                        release_first.set()
                        for thread in threads:
                            if thread.ident is not None:
                                thread.join(3)
                    self.assertTrue(second_entered.is_set())
                    self.assertFalse(any(thread.is_alive() for thread in threads))
                    self.assertEqual(errors, [])
                    self.assertEqual(held, {})


class DispatchClaimTests(unittest.TestCase):
    def test_recovery_waits_for_claim_and_reuses_token_after_broker_loss(self) -> None:
        now = datetime.now(timezone.utc)
        product = ProductRecord(id=uuid4(), status="queued", retry_state={})
        token = dispatch.prepare_product_dispatch(product, now=now)
        self.assertTrue(token)
        self.assertIsNone(dispatch.prepare_product_dispatch(product, now=now + timedelta(seconds=15)))
        self.assertEqual(dispatch.prepare_product_dispatch(product, now=now + timedelta(minutes=3)), token)
        product.dispatch_token = None
        product.dispatch_expires_at = now + timedelta(minutes=4)
        self.assertIsNone(dispatch.prepare_product_dispatch(product, now=now + timedelta(minutes=3)))
        self.assertNotEqual(dispatch.prepare_product_dispatch(product, now=now + timedelta(minutes=5)), token)

    def test_manual_round_resets_budgets_and_invalidates_old_messages(self) -> None:
        product = ProductRecord(
            id=uuid4(), status="queued", retry_state={"pipeline": 4},
            dispatch_token="old", dispatch_expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
        )
        token = dispatch.prepare_product_dispatch(product, new_run=True)
        self.assertNotEqual(token, "old")
        self.assertEqual(product.retry_state, {})
        product.status = "failed"
        self.assertIsNone(dispatch.prepare_product_dispatch(product))

    def test_dispatch_claim_is_committed_before_broker_send_and_survives_send_failure(self) -> None:
        product = ProductRecord(id=uuid4(), status="queued", retry_state={})
        db = MagicMock()
        db.__enter__.return_value = db
        db.scalar.return_value = product

        def fail(*_args):
            db.commit.assert_called_once()
            self.assertTrue(product.dispatch_token)
            raise ConnectionError("broker reply lost")

        with patch.object(dispatch, "SessionLocal", return_value=db), patch.object(
            actors.run_product, "send", side_effect=fail,
        ) as send, self.assertLogs(dispatch.logger, level="ERROR"):
            self.assertFalse(dispatch.dispatch_queued_product(product.id))
            self.assertFalse(dispatch.dispatch_queued_product(product.id))
        send.assert_called_once()
        self.assertIsNotNone(db.scalar.call_args.args[0]._for_update_arg)


class ImageSlotDispatchTests(unittest.TestCase):
    def test_dispatches_only_the_first_slot_for_each_product(self) -> None:
        class Db:
            def __init__(self):
                self.tasks = []

            def scalars(self, _statement):
                return SimpleNamespace(all=lambda: self.tasks)

            def add(self, task):
                self.tasks.append(task)

            def flush(self):
                for task in self.tasks:
                    task.id = task.id or uuid4()

            def commit(self):
                return None

        db = Db()
        product = SimpleNamespace(id=uuid4(), stage_snapshot={})
        step = SimpleNamespace(id=uuid4())
        attempt = SimpleNamespace(status="running", lease_expires_at=datetime.now(timezone.utc))
        profile = SimpleNamespace(
            slots=[SimpleNamespace(slot=f"slot-{index}") for index in range(3)], expected_count=3,
        )
        with patch("app.generation.profiles.image_profile", return_value=profile), patch.object(
            actors.run_image_generation_slot, "send",
        ) as send:
            actors._dispatch_image_generation_tasks(
                db, product, step, attempt,
                SimpleNamespace(template_key="amazon-us-v1", image_text_language="en"),
            )

        self.assertEqual([task.status for task in db.tasks], ["queued", "blocked", "blocked"])
        self.assertEqual(attempt.status, "waiting_children")
        send.assert_called_once_with(str(db.tasks[0].id), db.tasks[0].dispatch_token)


class _WorkerSession:
    def __init__(self, product, batch, step):
        self.product, self.batch, self.step = product, batch, step
        self.attempts = []
        self.bind = SimpleNamespace(dialect=SimpleNamespace(name="sqlite"))

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return None

    def get(self, model, _identifier):
        return self.product if model is ProductRecord else self.batch

    def scalar(self, statement):
        if statement.column_descriptions[0]["entity"] is PipelineStepRecord:
            return self.step
        return next((item for item in self.attempts if item.status == "waiting_rate_limit"
                     and item.lease_expires_at > datetime.now(timezone.utc)), None)

    def scalars(self, _statement):
        return SimpleNamespace(all=lambda: [self.product.status])

    def add(self, value):
        if isinstance(value, JobAttemptRecord):
            self.attempts.append(value)

    def flush(self):
        return None

    def commit(self):
        return None


class WorkerRecoveryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        directory = self.stack.enter_context(tempfile.TemporaryDirectory())
        draft = ProductDraft(status=ProductStatus.QUEUED, last_error="old error")
        self.product = ProductRecord(
            id=draft.id, batch_id=draft.batch_id, version=1, status="queued",
            draft=draft.model_dump(mode="json"), dispatch_token="first-token", retry_state={},
        )
        self.batch = BatchRecord(
            id=draft.batch_id, template_key="amazon-us-v1", config_version="v1",
            image_text_language="en", product_source="amazon", status="queued",
        )
        self.step = PipelineStepRecord(
            id=uuid4(), product_id=draft.id, name="generate_images", status="failed", attempt=7,
            idempotency_key="test-key", error_code="OLD", error_message="old error",
            finished_at=datetime.now(timezone.utc), duration_seconds=10,
        )
        self.db = _WorkerSession(self.product, self.batch, self.step)
        self.stack.enter_context(patch.object(actors, "SessionLocal", return_value=self.db))
        self.stack.enter_context(patch.object(actors, "_lock_pipeline_records", return_value=(self.product, self.batch)))
        self.stack.enter_context(patch.object(actors, "finalize_batch_if_terminal"))
        self.stack.enter_context(patch.object(actors, "_stage_idempotency_key", return_value="test-key"))
        self.stack.enter_context(patch.object(actors, "_stages_for_template", return_value=[
            ("generate_images", ProductStatus.GENERATING_IMAGES),
        ]))
        self.stack.enter_context(patch.object(actors, "get_settings", return_value=SimpleNamespace(
            storage_root=Path(directory), max_rate_limit_retries=2,
        )))
        self.stack.enter_context(patch.object(actors, "context_from_product", return_value=object()))
        self.stack.enter_context(patch.object(actors, "_apply_stage_data"))

    def run_stage(self, handler, token=None):
        token = token or self.product.dispatch_token
        with patch.dict(actors._STAGE_HANDLERS, {"generate_images": handler}):
            actors.run_product.fn(str(self.product.id), token)

    def new_delivery(self):
        self.product.dispatch_expires_at = None
        for attempt in self.db.attempts:
            if attempt.status == "waiting_rate_limit":
                attempt.lease_expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        return dispatch.prepare_product_dispatch(self.product)

    def test_stage_restart_clears_current_error_and_keeps_attempt_audit(self) -> None:
        historical = JobAttemptRecord(step_id=self.step.id, attempt=7, status="failed", error={"message": "old error"})
        self.db.attempts.append(historical)

        def succeed(_context):
            self.assertIsNone(self.step.error_code)
            self.assertIsNone(self.step.error_message)
            self.assertIsNone(self.step.finished_at)
            self.assertIsNone(self.step.duration_seconds)
            self.assertIsNone(self.product.draft["last_error"])
            return SimpleNamespace(status=StepStatus.SUCCEEDED, data={})

        self.run_stage(succeed)
        self.assertEqual(self.product.status, "completed")
        self.assertEqual(self.step.status, "succeeded")
        self.assertIsNone(self.step.error_message)
        self.assertEqual(historical.error, {"message": "old error"})

    def test_duplicate_or_obsolete_messages_do_not_repeat_stage(self) -> None:
        handler = MagicMock(side_effect=RuntimeError("temporary"))
        self.run_stage(handler, "first-token")
        self.assertEqual(self.product.status, "queued")
        self.run_stage(handler, "first-token")
        token = self.new_delivery()
        self.run_stage(handler, "first-token")
        self.assertEqual(handler.call_count, 1)
        self.run_stage(handler, token)
        self.assertEqual(handler.call_count, 2)

    def test_generic_failures_stop_after_three_retries_and_manual_round_can_restart(self) -> None:
        handler = MagicMock(side_effect=RuntimeError("temporary"))
        for index in range(4):
            if index:
                self.new_delivery()
            self.run_stage(handler)
            self.assertEqual(self.product.status, "failed" if index == 3 else "queued")
        self.assertEqual(handler.call_count, 4)
        self.run_stage(handler, "first-token")
        self.assertEqual(handler.call_count, 4)
        self.product.status = "queued"
        dispatch.prepare_product_dispatch(self.product, new_run=True)
        self.run_stage(lambda _: SimpleNamespace(status=StepStatus.SUCCEEDED, data={}))
        self.assertEqual(self.product.status, "completed")

    def test_reference_budget_is_independent_of_previous_stage_attempts(self) -> None:
        handler = MagicMock(side_effect=ExternalReferenceUnavailable("no external images"))
        self.run_stage(handler)
        self.assertEqual(self.product.status, "queued")
        self.assertEqual(self.step.status, "pending")
        self.new_delivery()
        self.run_stage(handler)
        self.assertEqual(self.product.status, "failed")
        self.assertEqual(handler.call_count, 2)

    def test_image_request_exhaustion_is_not_multiplied_by_stage_retries(self) -> None:
        handler = MagicMock(return_value=SimpleNamespace(
            status=StepStatus.FAILED, data={}, issues=[SimpleNamespace(
                code="IMAGE_GENERATION_REQUEST_FAILED", message="two network attempts failed",
            )],
        ))
        self.run_stage(handler)
        self.assertEqual(self.product.status, "failed")
        self.assertEqual(self.product.retry_state, {})

    def test_rate_limit_budget_does_not_count_old_non_rate_limit_attempts(self) -> None:
        handler = MagicMock(side_effect=VisionRateLimited("busy", retry_after=5))
        self.run_stage(handler)
        self.assertEqual(self.product.status, "queued")
        self.new_delivery()
        self.run_stage(handler)
        self.assertEqual(self.product.status, "failed")
        self.assertEqual(self.step.error_code, "VISION_RATE_LIMIT_EXHAUSTED")


if __name__ == "__main__":
    unittest.main()
