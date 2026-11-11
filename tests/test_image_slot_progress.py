"""Slot progress remains observable until the replacement image is uploaded."""

from contextlib import contextmanager, nullcontext
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import MagicMock, patch
from uuid import uuid4

from PIL import Image

from app.db.models import ImageGenerationTaskRecord
from app.domain.contracts import AssetRole, ProductDraft, StepStatus
from app.product_processing import image_asset
from app.vision.generated_subject import DETAIL_SUBJECT_SLOTS
from app.generation.rate_limit import ImageGenerationCancelled
from app.vision.contracts import VisionTransientFailure, VisionRateLimited
from app.worker import actors


class ImageSlotProgressTests(TestCase):
    def test_review_outage_keeps_outputs_for_human_but_valid_failure_regenerates(self):
        cases = ("outage", "rate_limit", "clear_failure")
        for case in cases:
            with self.subTest(case=case), TemporaryDirectory() as directory:
                root = Path(directory)
                main = root / "main.jpg"
                Image.new("RGB", (80, 80), "white").save(main)
                draft = ProductDraft(status="generating_images")
                product = SimpleNamespace(
                    id=draft.id, batch_id=draft.batch_id, draft=draft.model_dump(mode="json"),
                    status="generating_images", stage_snapshot={
                        "state": "awaiting_subject_review", "subject_review_token": "token",
                        "subject_review_round": 1, "subject_review_transient_retries": 2,
                    },
                )
                batch = SimpleNamespace(cancel_requested_at=None, image_text_language="en", template_key="amazon-us-v1")
                step = SimpleNamespace(id=uuid4(), config_version="v1")
                tasks = [ImageGenerationTaskRecord(
                    id=uuid4(), product_id=product.id, step_id=step.id,
                    slot=slot, position=index, status="succeeded", attempt=1, progress={},
                    result={"ok": True, "slot": slot, "output": str(main)},
                ) for index, slot in enumerate(DETAIL_SUBJECT_SLOTS)]
                audit = {"available": True, "slots": {
                    task.slot: {"decision": "fail" if index == 0 else "pass", "reason": "wrong subject"}
                    for index, task in enumerate(tasks)
                }}
                db = MagicMock()
                db.__enter__.return_value = db
                service_error = (VisionRateLimited("busy") if case == "rate_limit" else VisionTransientFailure("timeout"))
                with patch.object(actors, "SessionLocal", return_value=db), patch.object(
                    actors, "_lock_image_review_records", return_value=(batch, product, step, tasks),
                ), patch.object(actors, "get_settings", return_value=SimpleNamespace(
                    storage_root=root, max_vision_transient_retries=2,
                )), patch.object(actors, "context_from_product", return_value=SimpleNamespace(
                    seed_images=[main], action_reference_images=[], action_reference_facts=[],
                )), patch.object(actors, "load_dotenv", return_value={}), patch(
                    "app.vision.generated_subject.review_generated_product_subjects",
                    side_effect=service_error if case != "clear_failure" else None, return_value=audit,
                ), patch.object(actors, "_finish_image_generation_stage", return_value=False), patch.object(
                    actors.run_image_generation_slot, "send",
                ) as generate, patch.object(actors.review_product_generated_subjects, "send_with_options") as review_retry:
                    actors.review_product_generated_subjects.fn(str(step.id), "token")
                self.assertTrue(all(task.result["output"] == str(main) for task in tasks))
                self.assertTrue(main.is_file())
                review_retry.assert_not_called()
                if case == "clear_failure":
                    generate.assert_called_once_with(str(tasks[0].id), tasks[0].dispatch_token)
                    self.assertEqual(tasks[0].status, "queued")
                    self.assertEqual(tasks[0].progress["subject_retry_count"], 1)
                    self.assertEqual(tasks[0].result["subject_review"]["decision"], "fail")
                else:
                    generate.assert_not_called()
                    self.assertTrue(all(task.result["error_code"] == "IMAGE_SUBJECT_REVIEW_UNAVAILABLE" for task in tasks))
                    self.assertTrue(all(task.result["subject_review"]["decision"] == "unavailable" for task in tasks))
                    with patch.object(actors, "_finish_image_generation_stage", return_value=True):
                        self.assertTrue(actors.approve_product_generated_subjects(db, product, step, tasks, "reviewer"))
                    self.assertTrue(all(task.result["subject_review"]["manual_override"] for task in tasks))

    def test_product_retry_keeps_service_failure_images_waiting_for_human(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            output = root / "existing.jpg"
            Image.new("RGB", (80, 80), "white").save(output)
            product = SimpleNamespace(id=uuid4(), stage_snapshot={})
            step = SimpleNamespace(id=uuid4())
            tasks = [ImageGenerationTaskRecord(
                id=uuid4(), product_id=product.id, step_id=step.id, slot=slot, position=index,
                status="failed", result={"ok": True, "output": str(output),
                                         "error_code": "IMAGE_SUBJECT_REVIEW_UNAVAILABLE"},
            ) for index, slot in enumerate(DETAIL_SUBJECT_SLOTS)]
            db = MagicMock()
            db.scalars.return_value.all.return_value = tasks
            profile = SimpleNamespace(slots=[SimpleNamespace(slot=task.slot) for task in tasks])
            context = SimpleNamespace(template_key="amazon-us-v1", image_text_language="en")
            with patch("app.generation.profiles.image_profile", return_value=profile), patch.object(
                actors, "_finish_image_generation_stage", return_value=False,
            ) as finish, patch.object(actors.run_image_generation_slot, "send") as generate, patch.object(
                actors.review_product_generated_subjects, "send",
            ) as review:
                actors._dispatch_image_generation_tasks(db, product, step, SimpleNamespace(), context)
            generate.assert_not_called()
            review.assert_not_called()
            finish.assert_called_once()
            self.assertTrue(all(task.status == "failed" for task in tasks))

    def test_clear_subject_failure_cannot_be_manually_approved(self):
        product, step = SimpleNamespace(id=uuid4()), SimpleNamespace(id=uuid4())
        task = ImageGenerationTaskRecord(
            slot=DETAIL_SUBJECT_SLOTS[0], status="failed",
            result={"error_code": "IMAGE_SUBJECT_VALIDATION_FAILED"},
        )
        with self.assertRaisesRegex(ValueError, "明确判定主体不一致"):
            actors.approve_product_generated_subjects(MagicMock(), product, step, [task], "reviewer")

    def test_subject_failure_reason_reaches_context_and_survives_progress_resets(self):
        reason = "The drawer is open instead of closed."
        for automatic in (True, False):
            with self.subTest(automatic=automatic):
                draft = ProductDraft(status="generating_images")
                product = SimpleNamespace(
                    id=draft.id, batch_id=draft.batch_id, draft=draft.model_dump(mode="json"),
                    status="generating_images", stage_snapshot={},
                )
                step = SimpleNamespace(id=uuid4(), config_version="v1")
                task = ImageGenerationTaskRecord(
                    id=uuid4(), product_id=product.id, step_id=step.id, slot="02_detail_closeup",
                    position=1, status="queued", attempt=1, manual_retry=not automatic, dispatch_token="token",
                    result={"subject_review": {"decision": "fail", "reason": reason}},
                    progress={"subject_retry_strategy": True, "review_reason": reason} if automatic else {},
                )
                db = MagicMock()
                db.__enter__.return_value = db
                db.scalars.return_value.all.return_value = [task]
                with patch.object(actors, "SessionLocal", return_value=db), patch.object(
                    actors, "_lock_image_task_records", return_value=(None, product, step, task),
                ), patch.object(actors, "get_settings", return_value=SimpleNamespace(storage_root=Path("storage"))), patch.object(
                    actors, "context_from_product", return_value=SimpleNamespace(cancel_check=None),
                ) as context, patch("app.generation.rate_limit.product_image_generation_lock", return_value=nullcontext()), patch.object(
                    actors, "generate_images", side_effect=ImageGenerationCancelled("cancel"),
                ), patch.object(actors, "_queue_product_subject_review", return_value=None), patch.object(
                    actors, "_finish_image_generation_stage", return_value=False,
                ):
                    actors.run_image_generation_slot.fn(str(task.id), "token")
                self.assertEqual(context.call_args.kwargs["subject_review_reason"], reason)
                self.assertEqual(task.progress["review_reason"], reason)

    def test_reference_fallback_survives_request_heartbeats(self):
        task = ImageGenerationTaskRecord(
            id=uuid4(), step_id=uuid4(), slot="03_features_function",
            status="running", progress={}, updated_at=datetime.now(timezone.utc),
        )
        product = SimpleNamespace(status="generating_images", stage_snapshot={})
        db = MagicMock()
        db.__enter__.return_value = db
        db.scalars.return_value.all.return_value = [task]
        with patch.object(actors, "SessionLocal", return_value=db), patch.object(
            actors, "_lock_image_task_records", return_value=(None, product, None, task),
        ):
            actors._image_task_progress(task.id, {
                "state": "generating_without_references",
                "reference_mode": "input_main_only", "reference_source": "amazon",
                "reference_count": 0, "reference_message": "Amazon 未抓到参考图，进入无外部参考图生图",
            })
            actors._image_task_progress(task.id, {"state": "requesting", "request_elapsed_seconds": 15})
        self.assertEqual(task.progress["state"], "requesting")
        self.assertEqual(task.progress["reference_mode"], "input_main_only")
        self.assertIn("无外部参考图生图", product.stage_snapshot["reference_message"])

    def test_queued_template_retry_reads_source_after_lock_and_holds_lock_through_upload(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            old, new = root / "old.jpg", root / "plain.retry-2.jpg"
            Image.new("RGB", (480, 480), "black").save(old)
            Image.new("RGB", (480, 480), "white").save(new)
            draft = ProductDraft(status="completed", assets=[image_asset(old, AssetRole.MAIN)])
            product = SimpleNamespace(
                id=draft.id, batch_id=uuid4(), draft=draft.model_dump(mode="json"),
                status="completed", stage_snapshot={},
            )
            batch = SimpleNamespace(
                template_key="douyin-miaoshou-v1", image_text_language="zh-CN",
                product_source="amazon",
            )
            step = SimpleNamespace(id=uuid4(), config_version="v1")
            task = ImageGenerationTaskRecord(
                id=uuid4(), product_id=product.id, step_id=step.id, slot="00_product_main_text",
                status="queued", attempt=1, manual_retry=True, dispatch_token="token",
            )
            asset = SimpleNamespace(public_url="https://oss.test/old.jpg", public_verified=True)
            db = MagicMock()
            db.__enter__.return_value = db
            db.scalar.return_value = asset
            db.scalars.return_value.all.return_value = [task]
            held = False

            @contextmanager
            def lock(*_args, **_kwargs):
                nonlocal held
                plain = image_asset(new, AssetRole.GENERATED_MAIN_PLAIN)
                plain.origin, plain.slot = "generated", "00_product_main_plain"
                draft.assets.append(plain)
                product.draft = draft.model_dump(mode="json")
                held = True
                try:
                    yield
                finally:
                    self.assertEqual(task.status, "succeeded")
                    self.assertTrue(asset.public_verified)
                    held = False

            def generate(context):
                self.assertTrue(held)
                self.assertEqual(context.seed_images[0].resolve(), new.resolve())
                return SimpleNamespace(status=StepStatus.SUCCEEDED, data={
                    "images": [{"ok": True, "slot": task.slot, "output": str(root / "text.retry-2.jpg")}],
                })

            def upload(*_args, **_kwargs):
                self.assertTrue(held)
                return {"ok": True, "public_reachable": True, "public_url": "https://oss.test/new.jpg"}

            with patch.object(actors, "SessionLocal", return_value=db), patch.object(
                actors, "_lock_image_task_records", return_value=(batch, product, step, task),
            ), patch.object(
                actors, "get_settings", return_value=SimpleNamespace(storage_root=root),
            ), patch("app.generation.rate_limit.product_image_generation_lock", side_effect=lock), patch.object(
                actors, "generate_images", side_effect=generate,
            ), patch("app.config.load_dotenv", return_value={}), patch(
                "app.config.oss_is_configured", return_value=True,
            ), patch("app.assets.oss.OssAssetStore", return_value=SimpleNamespace(upload=upload)), patch.object(
                actors, "_apply_stage_data",
            ) as apply:
                apply.side_effect = lambda *_args: self.assertTrue(held)
                actors.run_image_generation_slot.fn(str(task.id), "token")
            self.assertFalse(held)
            self.assertEqual(task.status, "succeeded")
            self.assertEqual(asset.public_url, "https://oss.test/new.jpg")

    def test_image_cancellation_exception_stays_cancelled(self):
        draft = ProductDraft(status="generating_images")
        product = SimpleNamespace(
            id=draft.id, batch_id=draft.batch_id, draft=draft.model_dump(mode="json"),
            status="generating_images", stage_snapshot={},
        )
        batch = SimpleNamespace(cancel_requested_at=datetime.now(timezone.utc))
        step = SimpleNamespace(id=uuid4(), attempt=1, config_version="v1", status="running")
        task = ImageGenerationTaskRecord(
            id=uuid4(), product_id=product.id, step_id=step.id,
            slot="01_lifestyle_atmosphere", position=1, status="queued", attempt=0,
            manual_retry=False, dispatch_token="token", progress={},
        )
        attempt = SimpleNamespace(status="waiting_children", lease_expires_at=None)
        db = MagicMock()
        db.__enter__.return_value = db
        db.scalar.return_value = attempt
        with patch.object(actors, "SessionLocal", return_value=db), patch.object(
            actors, "_lock_image_task_records", side_effect=[
                (None, product, step, task), (None, product, step, task),
                (batch, product, step, task),
            ],
        ), patch.object(actors, "get_settings", return_value=SimpleNamespace(storage_root=Path("storage"))), patch.object(
            actors, "context_from_product", return_value=SimpleNamespace(cancel_check=None),
        ), patch("app.generation.rate_limit.product_image_generation_lock", return_value=nullcontext()), patch.object(
            actors, "generate_images", side_effect=ImageGenerationCancelled("图片任务已取消"),
        ):
            actors.run_image_generation_slot.fn(str(task.id), "token")

        self.assertEqual(task.status, "cancelled")
        self.assertEqual(task.error_message, "批次已取消")
        self.assertEqual(product.status, "cancelled")

    def test_resumed_retry_queues_only_later_blocked_slot(self):
        draft = ProductDraft(status="generating_images")
        product = SimpleNamespace(
            id=draft.id, batch_id=draft.batch_id, draft=draft.model_dump(mode="json"),
            status="generating_images", stage_snapshot={},
        )
        step = SimpleNamespace(id=uuid4(), config_version="v1")
        earlier = ImageGenerationTaskRecord(
            id=uuid4(), product_id=product.id, step_id=step.id,
            slot="01_lifestyle_atmosphere", position=1, status="succeeded", attempt=1,
        )
        task = ImageGenerationTaskRecord(
            id=uuid4(), product_id=product.id, step_id=step.id,
            slot="02_detail_closeup", position=2, status="queued", attempt=1,
            manual_retry=True, dispatch_token="token",
            progress={"resume_pipeline_after_retry": True},
        )
        later = ImageGenerationTaskRecord(
            id=uuid4(), product_id=product.id, step_id=step.id,
            slot="03_features_function", position=3, status="blocked", attempt=0,
        )
        db = MagicMock()
        db.__enter__.return_value = db
        db.scalars.return_value.all.return_value = [earlier, task, later]
        with patch.object(actors, "SessionLocal", return_value=db), patch.object(
            actors, "_lock_image_task_records", return_value=(None, product, step, task),
        ), patch.object(actors, "get_settings", return_value=SimpleNamespace(storage_root=Path("storage"))), patch.object(
            actors, "context_from_product", return_value=SimpleNamespace(cancel_check=None),
        ), patch("app.generation.rate_limit.product_image_generation_lock", return_value=nullcontext()), patch.object(
            actors, "generate_images", return_value=SimpleNamespace(
                status=StepStatus.SUCCEEDED, data={"images": [{"ok": True, "output": "new.jpg", "slot": task.slot}]},
            ),
        ), patch.object(actors, "_apply_stage_data"), patch.object(
            actors.run_image_generation_slot, "send",
        ) as send:
            actors.run_image_generation_slot.fn(str(task.id), "token")

        self.assertEqual(earlier.status, "succeeded")
        self.assertEqual(task.status, "succeeded")
        self.assertEqual(later.status, "queued")
        send.assert_called_once_with(str(later.id), later.dispatch_token)

    def test_resumed_last_slot_retry_never_restarts_earlier_slots(self):
        draft = ProductDraft(status="generating_images")
        product = SimpleNamespace(
            id=draft.id, batch_id=draft.batch_id, draft=draft.model_dump(mode="json"),
            status="generating_images", stage_snapshot={},
        )
        step = SimpleNamespace(id=uuid4(), config_version="v1")
        earlier = [ImageGenerationTaskRecord(
            id=uuid4(), product_id=product.id, step_id=step.id,
            slot=f"0{position}_slot", position=position, status="succeeded", attempt=1,
            result={"ok": True, "slot": f"0{position}_slot", "output": f"{position}.jpg"},
        ) for position in range(1, 4)]
        task = ImageGenerationTaskRecord(
            id=uuid4(), product_id=product.id, step_id=step.id,
            slot="04_usage_scenario", position=4, status="queued", attempt=1,
            manual_retry=True, dispatch_token="token",
            progress={"resume_pipeline_after_retry": True},
        )
        tasks = [*earlier, task]
        db = MagicMock()
        db.__enter__.return_value = db
        db.scalars.return_value.all.return_value = tasks
        with patch.object(actors, "SessionLocal", return_value=db), patch.object(
            actors, "_lock_image_task_records", return_value=(None, product, step, task),
        ), patch.object(actors, "get_settings", return_value=SimpleNamespace(storage_root=Path("storage"))), patch.object(
            actors, "context_from_product", return_value=SimpleNamespace(cancel_check=None),
        ), patch("app.generation.rate_limit.product_image_generation_lock", return_value=nullcontext()), patch.object(
            actors, "generate_images", return_value=SimpleNamespace(
                status=StepStatus.SUCCEEDED, data={"images": [{"ok": True, "output": "4.jpg", "slot": task.slot}]},
            ),
        ), patch.object(actors, "_apply_stage_data"), patch.object(
            actors, "_queue_product_subject_review", return_value=None,
        ), patch.object(actors, "_finish_image_generation_stage", return_value=True), patch.object(
            actors.run_image_generation_slot, "send",
        ) as send, patch.object(actors, "dispatch_queued_product") as resume:
            actors.run_image_generation_slot.fn(str(task.id), "token")

        self.assertTrue(all(item.status == "succeeded" for item in earlier))
        self.assertEqual(task.status, "succeeded")
        send.assert_not_called()
        resume.assert_called_once_with(product.id)

    def test_manual_subject_approval_clears_blockers_and_finishes_image_stage(self):
        product = SimpleNamespace(stage_snapshot={}, id=uuid4())
        step = SimpleNamespace(id=uuid4())
        tasks = [ImageGenerationTaskRecord(
            id=uuid4(), product_id=product.id, step_id=step.id,
            slot=slot, position=position, status="failed", attempt=1,
            manual_retry=False, dispatch_token="token", error_message="blocked",
            progress={"state": "subject_review_uncertain"},
            result={
                "ok": True, "error_code": "IMAGE_SUBJECT_VALIDATION_UNCERTAIN",
                "subject_review": {
                    "decision": "uncertain", "confidence": 0.0,
                    "reason": "missing contract",
                },
            },
        ) for position, slot in enumerate(DETAIL_SUBJECT_SLOTS)]
        with patch.object(actors, "_finish_image_generation_stage", return_value=True) as finish:
            resumed = actors.approve_product_generated_subjects(
                MagicMock(), product, step, tasks, "test-user",
            )
        self.assertTrue(resumed)
        finish.assert_called_once()
        self.assertTrue(all(task.status == "succeeded" for task in tasks))
        self.assertTrue(all("error_code" not in task.result for task in tasks))
        self.assertTrue(all(task.result["subject_review"]["manual_override"] for task in tasks))
        self.assertEqual(product.stage_snapshot["state"], "subject_review_manually_approved")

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
