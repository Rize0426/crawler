"""验证 Top1 候选视觉语义复核的严格解析与联系表审计。"""

from __future__ import annotations

import json
import tempfile
import unittest
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import patch

from PIL import Image

from app.vision import candidate_semantics
from app.http_client import HttpRequestError
from app.vision.contracts import VisionTransientFailure


class CandidateSemanticReviewTests(unittest.TestCase):
    """确保语义复核不会把脏布尔值、百分制分数或漏项静默当成有效结果。"""

    def _records(self, root: Path) -> list[dict[str, object]]:
        """创建两张本地候选缩略图。"""

        records: list[dict[str, object]] = []
        for index, color in ((1, "black"), (2, "yellow")):
            path = root / f"candidate-{index}.jpg"
            Image.new("RGB", (64, 64), color).save(path)
            records.append({
                "candidate_index": index,
                "candidate_id": f"ITEM-{index}",
                "candidate_title": f"Candidate {index}",
                "candidate_categories": ["Models"],
                "thumbnail_file": str(path),
            })
        return records

    def test_review_builds_contact_sheet_and_normalizes_all_candidates(self) -> None:
        """一次响应必须覆盖全部候选，并计算稳定的语义总分。"""

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            input_image = root / "input.jpg"
            Image.new("RGB", (64, 64), "yellow").save(input_image)
            records = self._records(root)
            payload = {
                "candidates": [
                    {
                        "candidate_index": 1, "category_match": 0.1,
                        "structure_match": 0.2, "appearance_match": 0.3,
                        "same_product_type": False, "reference_usable": False,
                        "hard_conflict": True, "reason": "different class",
                    },
                    {
                        "candidate_index": 2, "category_match": 0.9,
                        "structure_match": 0.8, "appearance_match": 0.7,
                        "same_product_type": True, "reference_usable": True,
                        "hard_conflict": False, "reason": "matching model",
                    },
                ],
            }
            response = {"id": "resp-1", "output_text": json.dumps(payload)}
            with patch.object(candidate_semantics, "http_json", return_value=response), patch.object(
                candidate_semantics, "vision_request_slot", return_value=nullcontext(),
            ):
                audit = candidate_semantics.review_candidate_thumbnails(
                    input_images=[input_image],
                    candidates=records,
                    description={"category_hypotheses": ["mechanical model"]},
                    config={
                        "AIHUB_IMAGE_BASE_URL": "https://images.example/v1",
                        "AIHUB_IMAGE_API_KEY": "test-key",
                    },
                    destination=root / "semantic",
                )

            self.assertTrue((root / "semantic" / "semantic_contact_sheet.jpg").is_file())
            self.assertEqual(audit["candidates"][1]["semantic_score"], 0.84)
            self.assertTrue((root / "semantic" / "semantic_review.json").is_file())

    def test_review_rejects_string_boolean_and_percentage_score(self) -> None:
        """字符串 false 和百分制 95 都不能被静默转换成可信判断。"""

        records = [{"candidate_index": 1, "candidate_id": "ITEM-1"}]
        invalid_boolean = {"candidates": [{
            "candidate_index": 1, "category_match": 0.9, "structure_match": 0.9,
            "appearance_match": 0.9, "same_product_type": "false",
            "reference_usable": True, "hard_conflict": False,
        }]}
        invalid_score = {"candidates": [{
            "candidate_index": 1, "category_match": 95, "structure_match": 0.9,
            "appearance_match": 0.9, "same_product_type": True,
            "reference_usable": True, "hard_conflict": False,
        }]}

        with self.assertRaisesRegex(ValueError, "布尔字段"):
            candidate_semantics._normalize_reviews(invalid_boolean, records)
        with self.assertRaisesRegex(ValueError, "0 到 1"):
            candidate_semantics._normalize_reviews(invalid_score, records)

    def test_transient_connection_failure_retries_same_model_with_configured_timeout(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            input_image = root / "input.jpg"
            Image.new("RGB", (64, 64), "yellow").save(input_image)
            records = self._records(root)
            payload = {"candidates": [
                {
                    "candidate_index": record["candidate_index"], "category_match": 0.9,
                    "structure_match": 0.8, "appearance_match": 0.7,
                    "same_product_type": True, "reference_usable": True,
                    "hard_conflict": False, "reason": "match",
                }
                for record in records
            ]}
            with patch.object(
                candidate_semantics, "http_json",
                side_effect=[HttpRequestError("SSL EOF"), {"id": "resp-2", "output_text": json.dumps(payload)}],
            ) as request, patch.object(
                candidate_semantics, "vision_request_slot", return_value=nullcontext(),
            ), patch.object(candidate_semantics.time, "sleep"):
                audit = candidate_semantics.review_candidate_thumbnails(
                    input_images=[input_image], candidates=records, description={},
                    config={
                        "AIHUB_IMAGE_BASE_URL": "https://images.example/v1",
                        "AIHUB_IMAGE_API_KEY": "test-key", "AIHUB_VISION_RETRIES": "1",
                        "AIHUB_VISION_TIMEOUT": "123",
                    },
                    destination=root / "semantic",
                )

            self.assertTrue(audit["available"])
            self.assertEqual(request.call_count, 2)
            self.assertEqual(request.call_args.kwargs["timeout"], 123)
            self.assertTrue(audit["attempts"][0]["transient"])
            self.assertEqual(audit["attempts"][1]["request_attempt"], 2)

    def test_all_models_transport_failure_raises_distinct_transient_error(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            input_image = root / "input.jpg"
            Image.new("RGB", (64, 64), "yellow").save(input_image)
            records = self._records(root)
            with patch.object(
                candidate_semantics, "http_json", side_effect=HttpRequestError("read timed out"),
            ), patch.object(
                candidate_semantics, "vision_request_slot", return_value=nullcontext(),
            ), self.assertRaisesRegex(VisionTransientFailure, "连接失败"):
                candidate_semantics.review_candidate_thumbnails(
                    input_images=[input_image], candidates=records, description={},
                    config={
                        "AIHUB_IMAGE_BASE_URL": "https://images.example/v1",
                        "AIHUB_IMAGE_API_KEY": "test-key", "AIHUB_VISION_RETRIES": "0",
                        "AIHUB_VISION_PRIMARY_MODEL": "primary", "AIHUB_VISION_FALLBACK_MODEL": "fallback",
                    },
                    destination=root / "semantic",
                )

            audit = json.loads((root / "semantic" / "semantic_review.json").read_text(encoding="utf-8"))
            self.assertEqual([item["model"] for item in audit["attempts"]], ["primary", "fallback"])
            self.assertTrue(all(item["transient"] for item in audit["attempts"]))


if __name__ == "__main__":
    unittest.main()
