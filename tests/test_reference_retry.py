"""Recovery invalidates reference prerequisites without regenerating successful images."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock
from uuid import uuid4

from app.pipeline.reference_retry import apply_reference_retry, invalidate_reference_retry, reference_retry_scope


class ReferenceRetryTests(TestCase):
    def test_no_reference_decision_does_not_reopen_candidates_after_unrelated_failure(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "reference_generation_fallback.json").write_text(
                '{"selection_mode":"input_main_only"}', encoding="utf-8",
            )
            (root / "reference_downloads.json").write_text(json.dumps({
                "failures": [{"reason": "empty_candidate_pool"}],
            }), encoding="utf-8")
            for code in ("IMAGE_GENERATION_REQUEST_FAILED", "IMAGE_SUBJECT_REVIEW_UNAVAILABLE"):
                self.assertIsNone(reference_retry_scope(root, code))
            self.assertEqual(reference_retry_scope(root, "REFERENCE_CANDIDATES_EMPTY"), "candidates")

    def test_scopes_and_legacy_detection(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            self.assertEqual(reference_retry_scope(root, "REFERENCE_CANDIDATES_MISSING"), "candidates")
            self.assertIsNone(reference_retry_scope(root, "IMAGE_GENERATION_REQUEST_FAILED"))
            (root / "reference_downloads.json").write_text(json.dumps({
                "failures": [{"reason": "empty_candidate_pool"}],
            }), encoding="utf-8")
            self.assertEqual(reference_retry_scope(root, "IMAGE_GENERATION_REQUEST_FAILED"), "candidates")
            (root / "reference_candidate_pool.json").write_text('[{"id":"A"}]', encoding="utf-8")
            self.assertEqual(reference_retry_scope(root, "REFERENCE_DOWNLOAD_FAILED"), "references")
            self.assertEqual(reference_retry_scope(root, "REFERENCE_DOWNLOAD_FAILED", "references"), "candidates")
            for code in ("IMAGE_GENERATION_FAILED", "IMAGE_SUBJECT_VALIDATION_FAILED", None):
                self.assertIsNone(reference_retry_scope(root, code))
            (root / "reference_candidate_pool.json").write_text("{broken", encoding="utf-8")
            self.assertEqual(reference_retry_scope(root, "REFERENCE_CANDIDATES_EMPTY"), "candidates")

    def test_retry_preserves_successful_images_fields_and_unrelated_manifests(self):
        for scope in ("candidates", "references"):
            with self.subTest(scope=scope), TemporaryDirectory() as directory:
                root = Path(directory)
                protected = [
                    "inputs/product_facts.json", "prepared/white-main.jpg",
                    "images/00_product_main_plain.jpg", "images/01_detail.jpg",
                    "manifests/generate_copy.json",
                    "manifests/generate_images.00_product_main_plain.checkpoint.json",
                ]
                invalidated = ["reference_preparation_cache.json", "reference_selection.json", "reference_downloads.json",
                               "reference_generation_fallback.json"]
                collection = ["manifests/collect_candidates.json", "manifests/rank_candidates.json", "reference_candidate_pool.json"]
                for name in protected + invalidated + collection:
                    path = root / name
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_text("existing", encoding="utf-8")
                invalidate_reference_retry(root, scope)
                self.assertTrue(all((root / name).read_text() == "existing" for name in protected))
                self.assertTrue(all(not (root / name).exists() for name in invalidated))
                self.assertTrue(all((root / name).exists() == (scope == "references") for name in collection))
                invalidate_reference_retry(root, scope)

    def test_worker_reopens_prerequisites_once_and_keeps_product_version(self):
        for scope in ("candidates", "references"):
            with self.subTest(scope=scope), TemporaryDirectory() as directory:
                product = SimpleNamespace(
                    id=uuid4(), batch_id=uuid4(), version=4,
                    stage_snapshot={"reference_retry_scope": scope, "other": "preserved"},
                )
                steps = [SimpleNamespace(status="failed", finished_at="old", error_code="old", error_message="old")]
                db = Mock()
                db.get.return_value = SimpleNamespace(config_version="v1")
                db.scalars.return_value.all.return_value = steps
                apply_reference_retry(db, product, Path(directory))
                query = str(db.scalars.call_args.args[0].compile(compile_kwargs={"literal_binds": True}))
                self.assertEqual("collect_candidates" in query, scope == "candidates")
                self.assertEqual("rank_candidates" in query, scope == "candidates")
                self.assertEqual(steps[0].status, "pending")
                self.assertEqual(product.version, 4)
                self.assertEqual(product.stage_snapshot, {"other": "preserved", "last_reference_retry_scope": scope})
                apply_reference_retry(db, product, Path(directory))
                db.commit.assert_called_once()
