"""验证单图外部参考图延迟重试一次后终止。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from dramatiq.middleware.time_limit import TimeLimitExceeded

from app.single_image_generation import service
from app.vision.contracts import ExternalReferenceUnavailable, VisionRateLimited


class _Session:
    """为任务阶段测试提供最小事务接口，不依赖本机 PostgreSQL。"""

    def __init__(self, job) -> None:
        self.job = job
        self.bind = SimpleNamespace(dialect=SimpleNamespace(name="sqlite"))

    def __enter__(self):
        return self

    def __exit__(self, *_args) -> None:
        return None

    def get(self, _model, _job_id):
        return self.job

    def commit(self) -> None:
        return None

    def rollback(self) -> None:
        return None

    def refresh(self, _job) -> None:
        return None


class ReferenceRetryLimitTests(unittest.TestCase):
    """确保空外部图的第一次重试可恢复，第二次会持久化失败。"""

    def test_zero_external_images_wait_once_then_fail(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            job = SimpleNamespace(
                id=uuid4(), status="queued", input_path=str(root / "inputs" / "input.jpg"),
                stage_snapshot={}, retry_count=0, retry_slot=None, next_retry_at=None,
                error_code=None, error_message=None, image_text_language="en",
                result={}, upload_to_oss=False,
            )
            description = {"search_keyword_en": "test item"}
            raw_top = {"id": "TEST"}
            with patch.object(service, "SessionLocal", side_effect=lambda: _Session(job)), patch.object(
                service, "load_dotenv", return_value={},
            ), patch.object(service, "describe_single_product_image", return_value=description), patch.object(
                service, "collect_top_product", return_value=(raw_top, "amazon", []),
            ) as collect, patch.object(
                service, "download_reference_candidates", side_effect=ExternalReferenceUnavailable("0 valid images"),
            ) as download, patch.object(service, "generate_detail_image") as generate:
                service.execute_single_image_job(job.id)
                self.assertEqual(job.status, "waiting_rate_limit")
                self.assertEqual(job.stage_snapshot["external_reference_retry_count"], 1)
                self.assertIsNotNone(job.next_retry_at)
                self.assertEqual(download.call_count, 1)

                # 模拟数据库恢复扫描在 next_retry_at 到期后的重新投递。
                job.status = "queued"
                service.execute_single_image_job(job.id)

            self.assertEqual(job.status, "failed")
            self.assertEqual(job.error_code, "EXTERNAL_REFERENCE_UNAVAILABLE")
            self.assertIn("单次延迟重试后", job.error_message)
            self.assertIsNone(job.next_retry_at)
            self.assertEqual(job.stage_snapshot["external_reference_retry_count"], 1)
            self.assertEqual(download.call_count, 2)
            collect.assert_called_once()
            generate.assert_not_called()

    def test_vision_rate_limit_stops_at_configured_total(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            job = SimpleNamespace(
                id=uuid4(), status="queued", input_path=str(root / "inputs" / "input.jpg"),
                stage_snapshot={}, retry_count=1, retry_slot=None, next_retry_at=None,
                error_code=None, error_message=None, image_text_language="en",
                result={}, upload_to_oss=False,
            )
            with patch.object(service, "SessionLocal", side_effect=lambda: _Session(job)), patch.object(
                service, "load_dotenv", return_value={},
            ), patch.object(
                service, "get_settings", return_value=SimpleNamespace(max_rate_limit_retries=2),
            ), patch.object(
                service, "describe_single_product_image", side_effect=VisionRateLimited("busy", retry_after=5),
            ):
                service.execute_single_image_job(job.id)

            self.assertEqual(job.status, "failed")
            self.assertEqual(job.retry_count, 2)
            self.assertEqual(job.error_code, "VISION_RATE_LIMIT_EXHAUSTED")
            self.assertIsNone(job.next_retry_at)


class ImageManualRetryTests(unittest.TestCase):
    """验证人工重试会开启新轮次，并在成功后补齐尚未执行的图片。"""

    def test_failed_main_image_starts_fresh_retry_and_continues_remaining_slots(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            job = SimpleNamespace(
                id=uuid4(), status="queued", input_path=str(root / "input" / "input.jpg"),
                stage_snapshot={
                    "description": {
                        "product_title_en": "Space Rocket Decor",
                        "product_description_en": "A 3D printed desktop rocket decoration.",
                    },
                    "selected_reference_paths": [str(root / "reference.jpg")],
                    "source": "amazon",
                    "top1": {"title": "Reference product"},
                    "image_attempt_counts": {service.PRODUCT_MAIN_PLAIN_SLOT: 2},
                },
                retry_count=0, retry_slot=service.PRODUCT_MAIN_PLAIN_SLOT, next_retry_at=None,
                error_code="IMAGE_RETRY_EXHAUSTED", error_message="previous failure",
                image_text_language="en",
                result={"images": [{
                    "ok": False, "slot": service.PRODUCT_MAIN_PLAIN_SLOT, "error": "previous failure",
                }]},
                upload_to_oss=False,
            )

            def successful_main(output, *_args, **_kwargs):
                return {"ok": True, "output": str(output), "attempts": 0}

            def successful_result(_config, _prompt, output, *_args, **_kwargs):
                return {"ok": True, "output": str(output), "attempts": 1}

            with patch.object(service, "SessionLocal", side_effect=lambda: _Session(job)), patch.object(
                service, "load_dotenv", return_value={},
            ), patch.object(
                service, "generate_local_product_main_image", side_effect=successful_main,
            ) as generate_main, patch.object(
                service, "generate_detail_image", side_effect=successful_result,
            ) as generate_detail, patch.object(
                service, "_register_file", side_effect=lambda *_args, **_kwargs: SimpleNamespace(id=uuid4()),
            ):
                service.execute_single_image_job(job.id)

            self.assertEqual(job.status, "completed")
            self.assertEqual(job.result["images_ok"], 6)
            self.assertEqual(len(job.result["images"]), 6)
            self.assertEqual(generate_main.call_count, 2)
            self.assertNotIn("retries", generate_main.call_args.kwargs)
            self.assertEqual(generate_detail.call_count, 4)
            self.assertEqual(job.stage_snapshot["image_attempt_counts"][service.PRODUCT_MAIN_PLAIN_SLOT], 3)


class ImageWorkerTimeoutTests(unittest.TestCase):
    """确保 worker 异步时限中断会形成可观察、可重试的槽位失败。"""

    def test_time_limit_marks_current_slot_failed(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            job = SimpleNamespace(
                id=uuid4(), status="queued", input_path=str(root / "input" / "input.jpg"),
                stage_snapshot={
                    "description": {
                        "product_title_en": "Space Rocket Decor",
                        "product_description_en": "A desktop rocket decoration.",
                    },
                    "selected_reference_paths": [str(root / "reference.jpg")],
                    "source": "amazon",
                    "top1": {"title": "Reference product"},
                },
                retry_count=0, retry_slot=None, next_retry_at=None,
                error_code=None, error_message=None, image_text_language="en",
                result={"images": []}, upload_to_oss=False,
            )

            with patch.object(service, "SessionLocal", side_effect=lambda: _Session(job)), patch.object(
                service, "load_dotenv", return_value={},
            ), patch.object(
                service, "generate_local_product_main_image", side_effect=TimeLimitExceeded(),
            ), patch.object(service, "generate_detail_image") as generate_detail:
                service.execute_single_image_job(job.id)

            self.assertEqual(job.status, "failed")
            self.assertEqual(job.error_code, "IMAGE_WORKER_TIME_LIMIT")
            self.assertEqual(job.stage_snapshot["stage"], "failed")
            self.assertEqual(job.stage_snapshot["failed_image_slot"], service.PRODUCT_MAIN_PLAIN_SLOT)
            self.assertEqual(job.result["images_ok"], 0)
            self.assertEqual(job.result["images"], [{
                "ok": False,
                "slot": service.PRODUCT_MAIN_PLAIN_SLOT,
                "error": "单图任务超过 worker 执行时限，当前图片生成已停止，可重新生成该图片",
            }])
            self.assertTrue((root / f"{service.PRODUCT_MAIN_PLAIN_SLOT}.response.json").is_file())
            generate_detail.assert_not_called()

    def test_actor_time_limit_exceeds_default_ten_minutes(self) -> None:
        from app.worker.actors import run_product, run_single_image_job

        self.assertEqual(run_single_image_job.options["time_limit"], 90 * 60 * 1000)
        self.assertEqual(run_product.options["time_limit"], 90 * 60 * 1000)

    def test_second_detail_timeout_preserves_completed_images_and_marks_slot(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            job = SimpleNamespace(
                id=uuid4(), status="queued", input_path=str(root / "input" / "input.jpg"),
                stage_snapshot={
                    "description": {
                        "product_title_en": "Windmill House Model",
                        "product_description_en": "A hand-cranked decorative windmill house model.",
                    },
                    "selected_reference_paths": [str(root / "reference.jpg")],
                    "source": "amazon",
                    "top1": {"title": "Reference product"},
                },
                retry_count=0, retry_slot=None, next_retry_at=None,
                error_code=None, error_message=None, image_text_language="en",
                result={"images": []}, upload_to_oss=False,
            )

            def successful_main(output, *_args, **_kwargs):
                return {"ok": True, "output": str(output), "attempts": 0}

            def successful_result(_config, _prompt, output, *_args, **_kwargs):
                return {"ok": True, "output": str(output), "attempts": 1}

            detail_calls = 0

            def detail_result(*args, **kwargs):
                nonlocal detail_calls
                detail_calls += 1
                if detail_calls == 2:
                    raise TimeLimitExceeded()
                return successful_result(*args, **kwargs)

            with patch.object(service, "SessionLocal", side_effect=lambda: _Session(job)), patch.object(
                service, "load_dotenv", return_value={},
            ), patch.object(
                service, "generate_local_product_main_image", side_effect=successful_main,
            ), patch.object(
                service, "generate_detail_image", side_effect=detail_result,
            ) as generate_detail, patch.object(
                service, "_register_file", side_effect=lambda *_args, **_kwargs: SimpleNamespace(id=uuid4()),
            ):
                service.execute_single_image_job(job.id)

            results = {item["slot"]: item for item in job.result["images"]}
            self.assertEqual(job.status, "failed")
            self.assertEqual(job.result["images_ok"], 3)
            self.assertTrue(results[service.PRODUCT_MAIN_PLAIN_SLOT]["ok"])
            self.assertTrue(results[service.PRODUCT_MAIN_TEXT_SLOT]["ok"])
            self.assertTrue(results["01_lifestyle_atmosphere"]["ok"])
            self.assertFalse(results["02_detail_closeup"]["ok"])
            self.assertNotIn("03_features_function", results)
            self.assertNotIn("04_dimensions_specs", results)
            self.assertEqual(job.stage_snapshot["failed_image_slot"], "02_detail_closeup")
            self.assertEqual(generate_detail.call_count, 2)

    def test_cancel_during_image_request_cannot_be_overwritten_by_completion(self) -> None:
        """外部生图返回后必须重读取消状态，不能登记结果或写 completed。"""

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            job = SimpleNamespace(
                id=uuid4(), status="queued", input_path=str(root / "input" / "input.jpg"),
                stage_snapshot={
                    "description": {"product_title_en": "Desk Organizer"},
                    "selected_reference_paths": [str(root / "reference.jpg")],
                    "source": "amazon", "top1": {"title": "Reference product"},
                },
                retry_count=0, retry_slot=None, next_retry_at=None,
                error_code=None, error_message=None, image_text_language="en",
                result={"images": []}, upload_to_oss=False,
            )

            def cancel_while_generating(*_args, **_kwargs):
                job.status = "cancelled"
                return {"ok": True, "output": str(root / "images" / "ignored.jpg"), "attempts": 1}

            with patch.object(service, "SessionLocal", side_effect=lambda: _Session(job)), patch.object(
                service, "load_dotenv", return_value={},
            ), patch.object(
                service, "generate_local_product_main_image", side_effect=cancel_while_generating,
            ), patch.object(service, "generate_detail_image") as generate_detail, patch.object(
                service, "_register_file",
            ) as register_file:
                service.execute_single_image_job(job.id)

            self.assertEqual(job.status, "cancelled")
            self.assertEqual(job.result["images"], [])
            register_file.assert_not_called()
            generate_detail.assert_not_called()


if __name__ == "__main__":
    unittest.main()
