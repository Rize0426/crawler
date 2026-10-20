from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from PIL import Image

from app.domain.contracts import AssetRole, InputAsset, ProductDraft, StepStatus
from app.pipeline.context import context_from_product
from app.pipeline.stages import generate_images
from app.vision.generated_subject import _normalize


class GeneratedSubjectReviewTests(unittest.TestCase):
    def _context(self, root: Path, *, slot: str = "03_features_function", force: bool = False):
        main = root / "main.jpg"
        references = [root / "reference-a.jpg", root / "reference-b.jpg"]
        Image.new("RGB", (80, 80), "white").save(main)
        for index, reference in enumerate(references):
            Image.new("RGB", (80, 80), (20 + index, 60, 120)).save(reference)
        product = ProductDraft(assets=[
            InputAsset(
                role=AssetRole.MAIN, path=str(main), filename=main.name,
                mime_type="image/jpeg", width=80, height=80, sha256="a" * 64,
            ),
            *[
                InputAsset(
                    role=AssetRole.STYLE_REFERENCE, path=str(path), filename=path.name,
                    mime_type="image/jpeg", width=80, height=80, sha256=f"{index + 1}" * 64,
                    position=index + 1,
                ) for index, path in enumerate(references)
            ],
        ])
        context = context_from_product(
            product, root / "output", template_key="amazon-us-v1", image_text_language="zh-CN",
            requested_image_slot=slot, force_image_generation=force, image_task_attempt=2,
        )
        return context, main, references

    def _reference_selector(self, references: list[Path]):
        def select(*, destination: Path, **_kwargs):
            (destination / "reference_selection.json").write_text(json.dumps({
                "selected_sources": [
                    {"candidate_id": f"candidate-{index}", "url": f"https://example.test/{index}", "file": str(path)}
                    for index, path in enumerate(references)
                ],
            }), encoding="utf-8")
            return references
        return select

    def test_failed_first_review_regenerates_with_fewer_references_and_passes(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            context, main, references = self._context(root)
            generation_calls = []
            progress = []
            context.progress_callback = progress.append

            def generate(_config, prompt, output, _inputs, **kwargs):
                generation_calls.append({"prompt": prompt, "output": output, **kwargs})
                output.parent.mkdir(parents=True, exist_ok=True)
                Image.new("RGB", (80, 80), "green").save(output)
                return {"ok": True, "output": str(output.resolve())}

            review_calls = []

            def review(**kwargs):
                review_calls.append(kwargs)
                passed = len(review_calls) == 2
                return {
                    "available": True, "passed": passed, "model": "vision-model",
                    "confidence": 0.91 if passed else 0.42,
                    "identity_confidence": 0.91 if passed else 0.42,
                    "subject_completeness": 0.94, "target_subject_visible": True,
                    "reference_product_intrusion": not passed, "subject_replaced": False,
                    "reason": "主体与原图一致" if passed else "参考商品与目标商品混淆",
                    "generation_round": len(review_calls), "threshold": 0.75,
                }

            with patch("app.config.load_dotenv", return_value={"AIHUB_BASE_URL": "https://vision.test/v1"}), patch(
                "app.vision.reference_service.ensure_generation_references",
                side_effect=self._reference_selector(references),
            ), patch("app.generation.images.generate_detail_image", side_effect=generate), patch(
                "app.vision.generated_subject.review_generated_feature_subject", side_effect=review,
            ):
                result = generate_images(context)

            self.assertEqual(result.status, StepStatus.SUCCEEDED)
            image = result.data["images"][0]
            self.assertTrue(image["ok"])
            self.assertTrue(image["subject_review"]["passed"])
            self.assertEqual(image["regeneration_count"], 1)
            self.assertEqual(len(generation_calls), 2)
            self.assertNotEqual(
                generation_calls[0]["request_idempotency_key"],
                generation_calls[1]["request_idempotency_key"],
            )
            self.assertEqual(len(generation_calls[0]["external_reference_paths"]), 2)
            self.assertEqual(len(generation_calls[1]["external_reference_paths"]), 1)
            self.assertEqual(review_calls[0]["original_image"], main)
            self.assertEqual(review_calls[1]["reference_images"], references[:1])
            audit = json.loads((context.output_dir / "audits" / "03_features_function.subject-review.json").read_text(encoding="utf-8"))
            self.assertEqual(audit["regeneration_count"], 1)
            self.assertEqual(len(audit["reference_images_by_round"][0]), 2)
            self.assertEqual(len(audit["reference_images_by_round"][1]), 1)
            self.assertEqual(
                [item["state"] for item in progress if item["state"] in {
                    "reviewing_subject", "regenerating_after_review", "reviewing_subject_again",
                }],
                ["reviewing_subject", "regenerating_after_review", "reviewing_subject_again"],
            )

    def test_two_failed_reviews_block_slot_and_leave_audit_reason(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            context, _main, references = self._context(root)

            def generate(_config, _prompt, output, _inputs, **_kwargs):
                output.parent.mkdir(parents=True, exist_ok=True)
                Image.new("RGB", (80, 80), "green").save(output)
                return {"ok": True, "output": str(output.resolve())}

            def review(**kwargs):
                round_number = kwargs["generation_round"]
                return {
                    "available": True, "passed": False, "model": "vision-model",
                    "confidence": 0.5, "identity_confidence": 0.5,
                    "subject_completeness": 0.88, "target_subject_visible": True,
                    "reference_product_intrusion": True, "subject_replaced": False,
                    "reason": f"第 {round_number} 轮参考主体侵入", "generation_round": round_number,
                    "threshold": 0.75,
                }

            with patch("app.config.load_dotenv", return_value={"AIHUB_BASE_URL": "https://vision.test/v1"}), patch(
                "app.vision.reference_service.ensure_generation_references",
                side_effect=self._reference_selector(references),
            ), patch("app.generation.images.generate_detail_image", side_effect=generate), patch(
                "app.vision.generated_subject.review_generated_feature_subject", side_effect=review,
            ):
                result = generate_images(context)

            self.assertEqual(result.status, StepStatus.FAILED)
            self.assertEqual(result.issues[0].code, "IMAGE_SUBJECT_VALIDATION_FAILED")
            self.assertIn("第 2 轮参考主体侵入", result.issues[0].message)
            self.assertFalse(result.data["images"][0]["ok"])
            self.assertEqual(result.data["images"][0]["regeneration_count"], 1)
            combined_audit = json.loads((context.output_dir / "audits" / "03_features_function.subject-review.json").read_text(encoding="utf-8"))
            self.assertEqual(combined_audit["attempts"][-1]["reason"], "第 2 轮参考主体侵入")

    def test_invalid_confidence_and_non_boolean_decisions_fail_closed(self) -> None:
        normalized = _normalize({
            "target_subject_visible": "true", "identity_confidence": "NaN",
            "subject_completeness": 0.99, "reference_product_intrusion": False,
            "subject_replaced": False,
        }, "vision-model", {})
        self.assertFalse(normalized["passed"])
        self.assertEqual(normalized["identity_confidence"], 0.0)
        self.assertFalse(normalized["target_subject_visible"])

    def test_product_main_slot_skips_external_reference_preparation(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            context, main, _references = self._context(root, slot="00_product_main_text")
            context.template_key = "douyin-miaoshou-v1"

            def generate(_config, _prompt, output, input_image, **_kwargs):
                self.assertEqual(input_image, main)
                output.parent.mkdir(parents=True, exist_ok=True)
                Image.new("RGB", (80, 80), "green").save(output)
                return {"ok": True, "output": str(output.resolve()), "reference_mode": "input_main_only"}

            with patch("app.config.load_dotenv", return_value={}), patch(
                "app.vision.reference_service.ensure_generation_references",
            ) as select_references, patch(
                "app.generation.images.generate_product_main_image", side_effect=generate,
            ):
                result = generate_images(context)

            self.assertEqual(result.status, StepStatus.SUCCEEDED)
            select_references.assert_not_called()
            audit = json.loads((context.output_dir / "image_input_audit.json").read_text(encoding="utf-8"))
            self.assertEqual(audit["reference_role"], "input_main_only")
            self.assertEqual(audit["request_images"], [str(main.resolve())])
            self.assertEqual(audit["references"], [])


if __name__ == "__main__":
    unittest.main()
