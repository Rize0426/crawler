import hashlib
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from PIL import Image

from app.api.validation import validate_product, validate_products
from app.domain.contracts import FieldSource, SourceField
from app.importers.title_ocr import (
    TITLE_OCR_VERSION, _ocr_reading, title_review_pending, verify_printed_title,
)
from app.product_preparation import apply_prepared_content
from app.product_processing import (
    ProductExtraction, _validated_extraction, _verify_extraction_title, build_draft,
    extraction_prompt_schema,
)
from tests.test_product_processing import semantic_extraction
from tests.test_unified_preparation import bundle


def tsv(text, confidence=95):
    return (
        "level\tconf\ttext\n"
        f"5\t{confidence}\t{text}\n"
    ).encode("utf-8")


class TitleSourceReviewTests(TestCase):
    def test_independent_disagreement_blocks_self_consistent_high_confidence_title(self):
        raw = semantic_extraction()
        wrong = "猫头鹰打炸了"
        raw["product_name"] = wrong
        raw["title_block"].update(
            text="04/30 " + wrong, selected_text=wrong, confidence=.99, spans=[],
        )
        facts = ProductExtraction.model_validate(raw)
        self.assertEqual(facts.product_name, wrong)
        with TemporaryDirectory() as directory:
            source = Path(directory) / "source.png"
            Image.new("RGB", (400, 600), "white").save(source)
            with patch("app.product_processing.verify_printed_title", return_value={
                "status": "mismatch", "reason": "原图读法存在分歧",
                "readings": [{"text": "猫头鹰打烊了", "confidence": .95}],
            }):
                verified = _verify_extraction_title(facts, [source])
        self.assertEqual(verified.product_name, "")
        self.assertEqual(verified.title_block.selected_text, wrong)
        verified.preparation = bundle()
        verified.preparation["publication"].update(title=wrong, main_image_title=wrong)
        verified.preparation["retrieval"]["zh-CN"]["title"] = wrong
        draft = build_draft(verified)
        self.assertFalse(draft.title.value)
        self.assertFalse(draft.main_image_title.value)
        self.assertTrue(title_review_pending(draft))
        issues = validate_products([draft], "douyin-miaoshou-v1", defer_preparation=True)
        guard = next(issue for issue in issues if issue.code == "TITLE_SOURCE_REVIEW_REQUIRED")
        self.assertEqual(guard.level.value, "error")
        self.assertIn("publication", draft.form_data["_preparation"]["errors"])

    def test_miaoshou_manual_confirmation_requires_both_visible_name_fields(self):
        raw = semantic_extraction()
        raw["title_verification"] = {"status": "uncertain", "reason": "文字待确认"}
        for template_key in ("douyin-miaoshou-v1", "miaoshou-crossborder-v1"):
            with self.subTest(template_key=template_key):
                draft = build_draft(ProductExtraction.model_validate(raw), template_key=template_key)
                draft.title = SourceField(value="Verified product title", source=FieldSource.MANUAL, confirmed=True)
                self.assertTrue(title_review_pending(draft, template_key))
                for defer_preparation in (False, True):
                    issues = validate_products([draft], template_key, defer_preparation=defer_preparation)
                    guard = next(issue for issue in issues if issue.code == "TITLE_SOURCE_REVIEW_REQUIRED")
                    self.assertEqual(guard.level.value, "error")
                    self.assertEqual(guard.field, "main_image_title")
                    self.assertIn("商品标题和主标题", guard.message)
                draft.main_image_title = draft.title.model_copy(deep=True)
                self.assertFalse(title_review_pending(draft, template_key))
                self.assertNotIn("TITLE_SOURCE_REVIEW_REQUIRED", {
                    issue.code for issue in validate_product(draft, template_key)
                })

    def test_amazon_title_review_does_not_require_or_change_main_image_title(self):
        raw = semantic_extraction()
        raw["title_verification"] = {"status": "uncertain", "reason": "文字待确认"}
        draft = build_draft(ProductExtraction.model_validate(raw), template_key="amazon-us-v1")
        draft.title = SourceField(value="Verified product title", source=FieldSource.VISION, confirmed=False)
        draft.main_image_title = SourceField(value=None, source=FieldSource.VISION, confirmed=False)
        original_main_title = draft.main_image_title.model_copy(deep=True)
        self.assertTrue(title_review_pending(draft))
        for defer_preparation in (False, True):
            with self.subTest(defer_preparation=defer_preparation):
                issues = validate_products([draft], "amazon-us-v1", defer_preparation=defer_preparation)
                guard = next(issue for issue in issues if issue.code == "TITLE_SOURCE_REVIEW_REQUIRED")
                self.assertEqual(guard.level.value, "error")
                self.assertEqual(guard.field, "title")
                self.assertNotIn("主标题", guard.message)
        draft.title = SourceField(value="Verified product title", source=FieldSource.MANUAL, confirmed=True)
        self.assertFalse(title_review_pending(draft))
        self.assertFalse(title_review_pending(draft, "amazon-us-v1"))
        # The batch template takes precedence over stale draft preparation metadata.
        draft.form_data["publication_template"] = "douyin-miaoshou-v1"
        for defer_preparation in (False, True):
            with self.subTest(defer_preparation=defer_preparation):
                self.assertNotIn("TITLE_SOURCE_REVIEW_REQUIRED", {
                    issue.code for issue in validate_products(
                        [draft], "amazon-us-v1", defer_preparation=defer_preparation,
                    )
                })
        self.assertEqual(draft.main_image_title, original_main_title)

    def test_model_cannot_supply_its_own_local_verification(self):
        raw = semantic_extraction()
        raw["title_verification"] = {"status": "matched", "version": TITLE_OCR_VERSION}
        facts = _validated_extraction({"output_text": json.dumps(raw)}, 1)
        self.assertEqual(facts.title_verification, {})
        self.assertNotIn("title_verification", extraction_prompt_schema()["properties"])

    def test_matching_local_reading_is_cached_by_source_and_selected_name(self):
        with TemporaryDirectory() as directory:
            source = Path(directory) / "source.png"
            Image.new("RGB", (400, 600), "white").save(source)
            facts = ProductExtraction.model_validate(semantic_extraction())
            result = {
                "version": TITLE_OCR_VERSION, "status": "matched",
                "source_sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
                "selected_text": facts.title_block.selected_text,
            }
            with patch("app.product_processing.verify_printed_title", return_value=result) as verify:
                checked = _verify_extraction_title(facts, [source])
                self.assertIs(_verify_extraction_title(checked, [source]), checked)
                verify.assert_called_once()
            self.assertEqual(checked.product_name, facts.product_name)

    def test_tsv_confidence_ignores_layout_rows_and_nonfinite_numbers(self):
        output = "level\tconf\ttext\n1\t-1\t\n5\t95\t猫头鹰\n5\t90\t打烊了\n5\tnan\t坏行\n"
        text, confidence = _ocr_reading(output.encode())
        self.assertEqual(text, "猫头鹰打烊了")
        self.assertAlmostEqual(confidence, .925)

    def test_local_crop_matches_spacing_and_is_bounded_without_guessing(self):
        with TemporaryDirectory() as directory:
            source = Path(directory) / "source.png"
            Image.new("RGB", (400, 600), "white").save(source)
            with patch("app.importers.title_ocr.shutil.which", return_value="tesseract"), patch(
                "app.importers.title_ocr.subprocess.run",
                return_value=SimpleNamespace(stdout=tsv("04/30 猫头鹰 打烊了")),
            ) as run:
                matched = verify_printed_title(source, [0, .3, 1, .4], "猫头鹰打烊了")
                self.assertEqual(matched["status"], "matched")
                run.assert_called_once()
                self.assertEqual(run.call_args.kwargs["timeout"], 8)
                self.assertEqual(run.call_args.kwargs["env"]["OMP_THREAD_LIMIT"], "1")
                self.assertIsInstance(run.call_args.kwargs["input"], bytes)
                run.reset_mock()
                mismatch = verify_printed_title(source, [0, .3, 1, .4], "猫头鹰打炸了")
                self.assertEqual(mismatch["status"], "mismatch")
                run.assert_called_once()
                self.assertEqual(mismatch["selected_text"], "猫头鹰打炸了")
                self.assertNotIn("corrected_title", mismatch)

    def test_timeout_missing_tool_and_low_confidence_remain_pending(self):
        with TemporaryDirectory() as directory:
            source = Path(directory) / "source.png"
            Image.new("RGB", (400, 600), "white").save(source)
            with patch("app.importers.title_ocr.shutil.which", return_value=None):
                self.assertEqual(verify_printed_title(
                    source, [0, .3, 1, .4], "原名"
                )["status"], "unavailable")
            with patch("app.importers.title_ocr.shutil.which", return_value="tesseract"), patch(
                "app.importers.title_ocr.subprocess.run",
                side_effect=subprocess.TimeoutExpired("tesseract", 8),
            ):
                self.assertEqual(verify_printed_title(
                    source, [0, .3, 1, .4], "原名"
                )["status"], "unavailable")
            with patch("app.importers.title_ocr.shutil.which", return_value="tesseract"), patch(
                "app.importers.title_ocr.subprocess.run",
                return_value=SimpleNamespace(stdout=tsv("原名", 30)),
            ):
                self.assertEqual(verify_printed_title(
                    source, [0, .3, 1, .4], "原名"
                )["status"], "uncertain")

    def test_chinese_publication_cannot_rename_a_reliable_source_name(self):
        draft = build_draft(ProductExtraction.model_validate(semantic_extraction()))
        raw = bundle()
        raw["publication"].update(title="小狗护食炸了", main_image_title="小狗护食炸了")
        apply_prepared_content(draft, raw, "douyin-miaoshou-v1")
        self.assertEqual(draft.title.value, "3D打印小狗护食员")
        self.assertEqual(draft.main_image_title.value, "小狗护食员")
