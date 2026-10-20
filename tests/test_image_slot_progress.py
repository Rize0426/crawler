"""Slot progress remains observable until the replacement image is uploaded."""

from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import MagicMock, patch
from uuid import uuid4

from app.db.models import ImageGenerationTaskRecord
from app.domain.contracts import ProductDraft, StepStatus
from app.vision.contracts import VisionTransientFailure
from app.worker import actors


class ImageSlotProgressTests(TestCase):
    def test_subject_review_recovery_waits_for_retry_and_recovers_stale_claim(self):
        now = datetime.now(timezone.utc)
        self.assertTrue(actors._subject_review_dispatch_ready({
            "state": "awaiting_subject_review", "subject_review_token": "token",
        }, now))
        self.assertFalse(actors._subject_review_dispatch_ready({
            "state": "subject_review_retry_wait", "subject_review_token": "token",
            "subject_review_retry_at": (now + timedelta(seconds=30)).isoformat(),
        }, now))
        self.assertFalse(actors._subject_review_dispatch_ready({
            "state": "subject_reviewing", "subject_review_token": "token",
            "subject_review_started_at": (now - timedelta(minutes=5)).isoformat(),
        }, now))
        self.assertTrue(actors._subject_review_dispatch_ready({
            "state": "subject_reviewing", "subject_review_token": "token",
            "subject_review_started_at": (now - timedelta(minutes=36)).isoformat(),
        }, now))

    def test_heartbeat_preserves_phase_start_and_does_not_overwrite_sibling(self):
        task = ImageGenerationTaskRecord(
            id=uuid4(), step_id=uuid4(), slot="03_features_function", status="running",
            progress={"subject_retry_strategy": True, "subject_retry_count": 1, "review_reason": "wrong subject"},
        )
        sibling = ImageGenerationTaskRecord(status="waiting_slot", progress={"state": "waiting_product_slot"})
        product = SimpleNamespace(status="completed", stage_snapshot={})
        db = MagicMock()
        db.__enter__.return_value = db
        db.scalars.return_value.all.return_value = [task, sibling]
        started = datetime.now(timezone.utc)
        with patch.object(actors, "SessionLocal", return_value=db), patch.object(
            actors, "_lock_image_task_records", return_value=(None, product, None, task),
        ), patch.object(actors, "_utc_now", side_effect=[started, started + timedelta(seconds=15), started + timedelta(seconds=30)]):
            actors._image_task_progress(task.id, {"state": "requesting", "request_attempt": 1})
            actors._image_task_progress(task.id, {"state": "requesting", "request_attempt": 1, "request_elapsed_seconds": 15})
            self.assertEqual(task.progress["phase_started_at"], started.isoformat())
            self.assertEqual(task.progress["request_elapsed_seconds"], 15)
            actors._image_task_progress(task.id, {"state": "subject_reviewing", "review_round": 1})
        self.assertEqual(task.progress["phase_started_at"], (started + timedelta(seconds=30)).isoformat())
        self.assertEqual(sibling.progress, {"state": "waiting_product_slot"})
        self.assertNotIn("request_attempt", task.progress)
        self.assertTrue(task.progress["subject_retry_strategy"])
        self.assertEqual(task.progress["subject_retry_count"], 1)
        self.assertEqual(task.progress["review_reason"], "wrong subject")
        self.assertEqual(db.commit.call_count, 3)

    def test_manual_retry_exposes_upload_phase_and_replaces_asset_only_after_verification(self):
        for reachable in (True, False):
            with self.subTest(reachable=reachable):
                draft = ProductDraft(status="completed")
                product = SimpleNamespace(
                    id=draft.id, batch_id=draft.batch_id, draft=draft.model_dump(mode="json"),
                    status="completed", stage_snapshot={},
                )
                step = SimpleNamespace(id=uuid4(), config_version="v1")
                task = ImageGenerationTaskRecord(
                    id=uuid4(), product_id=product.id, step_id=step.id,
                    slot="03_features_function", status="queued", attempt=1,
                    manual_retry=True, dispatch_token="token",
                )
                sibling = ImageGenerationTaskRecord(status="queued", slot="02_detail_closeup")
                asset = SimpleNamespace(public_url="https://oss.test/old.jpg", public_verified=True)
                db = MagicMock()
                db.__enter__.return_value = db
                db.scalar.return_value = asset
                db.scalars.return_value.all.return_value = [task, sibling]
                committed = []
                db.commit.side_effect = lambda: committed.append((task.status, dict(task.progress or {})))

                def upload(*_args, **_kwargs):
                    self.assertEqual(committed[-1][0], "running")
                    self.assertEqual(committed[-1][1]["state"], "uploading_retry")
                    apply.assert_not_called()
                    return {"ok": True, "public_reachable": reachable, "public_url": "https://oss.test/new.jpg"}

                with patch.object(actors, "SessionLocal", return_value=db), patch.object(
                    actors, "_lock_image_task_records", return_value=(None, product, step, task),
                ), patch.object(actors, "get_settings", return_value=SimpleNamespace(storage_root=Path("storage"))), patch.object(
                    actors, "context_from_product", return_value=SimpleNamespace(cancel_check=None),
                ), patch("app.generation.rate_limit.product_image_generation_lock", return_value=nullcontext()), patch.object(
                    actors, "generate_images", return_value=SimpleNamespace(
                        status=StepStatus.SUCCEEDED, data={"images": [{"ok": True, "output": "new.jpg", "slot": task.slot}]},
                    ),
                ), patch("app.config.load_dotenv", return_value={}), patch(
                    "app.config.oss_is_configured", return_value=True,
                ), patch("app.assets.oss.OssAssetStore", return_value=SimpleNamespace(upload=upload)), patch.object(
                    actors, "_apply_stage_data",
                ) as apply:
                    actors.run_image_generation_slot.fn(str(task.id), "token")
                self.assertEqual(task.status, "succeeded" if reachable else "failed")
                self.assertEqual(task.progress["state"], task.status)
                self.assertEqual(asset.public_url, "https://oss.test/new.jpg" if reachable else "https://oss.test/old.jpg")
                self.assertEqual(sibling.status, "queued")
                self.assertEqual(apply.call_count, 1 if reachable else 0)

    def test_transient_vision_failure_requeues_slot_without_cancelling_siblings(self):
        draft = ProductDraft(status="generating_images")
        product = SimpleNamespace(
            id=draft.id, batch_id=draft.batch_id, draft=draft.model_dump(mode="json"),
            status="generating_images", stage_snapshot={},
        )
        step = SimpleNamespace(id=uuid4(), config_version="v1")
        task = ImageGenerationTaskRecord(
            id=uuid4(), product_id=product.id, step_id=step.id,
            slot="02_detail_closeup", status="queued", attempt=0,
            manual_retry=False, dispatch_token="token", progress={},
        )
        sibling = ImageGenerationTaskRecord(
            id=uuid4(), product_id=product.id, step_id=step.id,
            slot="03_features_function", status="blocked", attempt=0, position=3,
        )
        db = MagicMock()
        db.__enter__.return_value = db
        db.scalars.return_value.all.return_value = [task, sibling]
        settings = SimpleNamespace(
            storage_root=Path("storage"), max_vision_transient_retries=2,
        )

        with patch.object(actors, "SessionLocal", return_value=db), patch.object(
            actors, "_lock_image_task_records", return_value=(None, product, step, task),
        ), patch.object(actors, "get_settings", return_value=settings), patch.object(
            actors, "context_from_product", return_value=SimpleNamespace(cancel_check=None),
        ), patch("app.generation.rate_limit.product_image_generation_lock", return_value=nullcontext()), patch.object(
            actors, "generate_images", side_effect=VisionTransientFailure("视觉连接失败", retry_after=7),
        ), patch.object(actors.run_image_generation_slot, "send_with_options") as resend:
            actors.run_image_generation_slot.fn(str(task.id), "token")

        self.assertEqual(task.status, "queued")
        self.assertEqual(task.progress["state"], "vision_retry_wait")
        self.assertEqual(task.progress["vision_transient_retries"], 1)
        self.assertEqual(task.progress["retry_after_seconds"], 7)
        self.assertEqual(sibling.status, "blocked")
        resend.assert_called_once_with(
            args=(str(task.id), task.dispatch_token), delay=7000,
        )

    def test_transient_vision_failure_cancels_siblings_only_after_budget_exhausted(self):
        draft = ProductDraft(status="generating_images")
        product = SimpleNamespace(
            id=draft.id, batch_id=draft.batch_id, draft=draft.model_dump(mode="json"),
            status="generating_images", stage_snapshot={},
        )
        step = SimpleNamespace(id=uuid4(), config_version="v1")
        task = ImageGenerationTaskRecord(
            id=uuid4(), product_id=product.id, step_id=step.id,
            slot="02_detail_closeup", status="queued", attempt=2, position=2,
            manual_retry=False, dispatch_token="token",
            progress={"vision_transient_retries": 2},
        )
        sibling = ImageGenerationTaskRecord(
            id=uuid4(), product_id=product.id, step_id=step.id,
            slot="03_features_function", status="blocked", attempt=0, position=3,
        )
        db = MagicMock()
        db.__enter__.return_value = db
        db.scalars.side_effect = [
            SimpleNamespace(all=lambda: [sibling]),
            SimpleNamespace(all=lambda: [task, sibling]),
        ]
        settings = SimpleNamespace(
            storage_root=Path("storage"), max_vision_transient_retries=2,
        )

        with patch.object(actors, "SessionLocal", return_value=db), patch.object(
            actors, "_lock_image_task_records", return_value=(None, product, step, task),
        ), patch.object(actors, "get_settings", return_value=settings), patch.object(
            actors, "context_from_product", return_value=SimpleNamespace(cancel_check=None),
        ), patch("app.generation.rate_limit.product_image_generation_lock", return_value=nullcontext()), patch.object(
            actors, "generate_images", side_effect=VisionTransientFailure("视觉连接失败", retry_after=7),
        ), patch.object(actors, "_finish_image_generation_stage", return_value=False), patch.object(
            actors.run_image_generation_slot, "send_with_options",
        ) as resend:
            actors.run_image_generation_slot.fn(str(task.id), "token")

        self.assertEqual(task.status, "failed")
        self.assertEqual(task.progress["vision_transient_retries"], 3)
        self.assertIn("重试次数已耗尽", task.error_message)
        self.assertEqual(sibling.status, "cancelled")
        resend.assert_not_called()
