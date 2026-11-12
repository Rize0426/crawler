"""Reuse existing evidence without weakening source/image checks or failure handling."""

import hashlib
import json
from contextlib import nullcontext
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from app.domain.contracts import FieldSource, ProductDraft, SourceField
from app.generation.detail_content import DETAIL_SLOTS, detail_sources_from_fields, prepare_detail_content_plan
from app.generation.rate_limit import ImageGenerationCancelled
from app.importers.service import complete_missing_fields
from app.pipeline.context import context_from_product
from app.product_processing import EXTRACTION_VERSION, ProductExtraction, build_draft


SETTINGS = {
    "AIHUB_BASE_URL": "https://model.invalid/v1", "AIHUB_API_KEY": "test-key",
    "AIHUB_TEXT_MODEL": "text-model",
}


class MissingFactCallTests(TestCase):
    def test_no_source_evidence_or_only_platform_ids_never_call_model(self):
        for text in ("", "3D打印马克杯，高品质摆件", "SPU、类目ID和品牌ID待填写"):
            with self.subTest(text=text), patch("app.importers.service.http_json") as request:
                draft, audit = complete_missing_fields(ProductDraft(), text, SETTINGS)
            request.assert_not_called()
            self.assertEqual(audit["reason"], "no_extractable_source_evidence")
            self.assertIsNone(draft.spu.value)
        draft = ProductDraft()
        for name in ("weight", "product_length", "product_width", "product_height"):
            getattr(draft, name).value = 1
        with patch("app.importers.service.http_json") as request:
            _, audit = complete_missing_fields(draft, "Weight: 0.3 kg; dimensions 10 mm", SETTINGS)
        request.assert_not_called()
        self.assertEqual(audit["remaining_fields"], ["spu", "category_id", "brand_id"])

    def test_deferring_model_keeps_local_parser_and_manual_fields(self):
        draft = ProductDraft(weight=SourceField(value=0.7, source=FieldSource.MANUAL))
        with patch("app.importers.service.http_json") as request:
            draft, audit = complete_missing_fields(
                draft, "SPU：SOURCE-001\n重量：0.3\n商品长度：20", SETTINGS, allow_model=False,
            )
        request.assert_not_called()
        self.assertEqual(draft.spu.value, "SOURCE-001")
        self.assertEqual(draft.product_length.value, 20)
        self.assertEqual(draft.weight.value, 0.7)
        self.assertEqual(audit["reason"], "deferred_to_image_analysis")

    def test_request_is_narrow_and_ignores_invented_platform_ids(self):
        response = {"choices": [{"message": {"content": json.dumps({
            "weight": 0.25, "spu": "INVENTED", "brand_id": 123, "product_height": 99,
        })}}]}
        with patch("app.importers.service.http_json", return_value=response) as request:
            draft, audit = complete_missing_fields(ProductDraft(), "The item weighs 250 grams.", SETTINGS)
        request.assert_called_once()
        self.assertEqual(audit["requested_fields"], ["weight"])
        self.assertEqual(draft.weight.value, 0.25)
        self.assertIsNone(draft.spu.value)
        self.assertIsNone(draft.brand_id.value)
        self.assertIsNone(draft.product_height.value)
        self.assertEqual(request.call_args.kwargs["retries"], 0)
        self.assertEqual(request.call_args.kwargs["timeout"], 15)

    def test_optional_timeout_returns_audit_instead_of_blocking_import(self):
        with patch("app.importers.service.http_json", side_effect=TimeoutError("offline")):
            draft, audit = complete_missing_fields(ProductDraft(), "The item weighs 250 grams.", SETTINGS)
        self.assertFalse(audit["ok"])
        self.assertIn("offline", audit["error"])
        self.assertIsNone(draft.weight.value)


class ProcessingDetailReuseTests(TestCase):
    def _options(self, root):
        visual = {
            "image_index": 0, "bbox": [.2, .2, .6, .6], "kind": "visual",
            "observation": "主体正面可见圆形按键", "confidence": .95,
        }
        facts = ProductExtraction.model_validate({
            "extraction_profile": EXTRACTION_VERSION, "product_name": "收纳摆件",
            "dimensions_mm": [None, None, None], "dominant_color": "蓝色",
            "design_inspiration": "弧形外壳", "function": "", "same_product": True,
            "subject": {"image_index": 0, "bbox": [.1, .1, .9, .9], "description": "完整收纳摆件"},
            "features": [{"kind": "structure", "fact": "圆形按键", "evidence": [visual]}],
            "functions": [{"fact": "桌面收纳", "evidence": [{
                "image_index": 0, "bbox": [.1, .9, .9, 1], "kind": "printed",
                "text": "桌面收纳", "confidence": .95,
            }]}],
        })
        draft = build_draft(facts)
        image = root / "main.jpg"
        image.write_bytes(b"verified-main")
        draft.form_data["_processing_detail_image_sha256"] = hashlib.sha256(image.read_bytes()).hexdigest()
        context = context_from_product(draft, root / "context", template_key="douyin-miaoshou-v1")
        frozen = json.loads(context.product_facts_path.read_text(encoding="utf-8"))
        self.assertEqual(frozen["detail_facts"], detail_sources_from_fields(draft.form_data))
        return {
            "sources": frozen["detail_facts"], "input_images": [image], "language": "zh-CN",
            "config": SETTINGS, "destination": root,
            "processing_evidence": frozen["processing_detail_evidence"],
        }

    def test_matching_evidence_reuses_both_slots_without_model(self):
        with TemporaryDirectory() as directory:
            options = self._options(Path(directory))
            with patch(
                "app.generation.detail_content.product_image_generation_lock", return_value=nullcontext(),
            ), patch("app.generation.detail_content.http_json") as request:
                first = prepare_detail_content_plan(**options)
                second = prepare_detail_content_plan(**options)
            request.assert_not_called()
            self.assertEqual(first["provider"], "processing_evidence")
            self.assertEqual(first["slots"][DETAIL_SLOTS[0]][0]["label"], "圆形按键")
            self.assertEqual(first["slots"][DETAIL_SLOTS[1]][0]["label"], "桌面收纳")
            self.assertEqual(first["fingerprint"], second["fingerprint"])

    def test_stale_unsafe_or_untranslatable_evidence_uses_original_planner(self):
        for change in ("source", "image", "invalid", "english", "hidden_view", "restricted", "long"):
            with self.subTest(change=change), TemporaryDirectory() as directory:
                options = self._options(Path(directory))
                evidence = options["processing_evidence"]
                if change == "source":
                    options["sources"][DETAIL_SLOTS[0]] += "手工新描述"
                elif change == "image":
                    options["input_images"][0].write_bytes(b"different-main")
                elif change == "invalid":
                    evidence["extraction"] = {}
                elif change == "english":
                    options["language"] = "en"
                elif change == "hidden_view":
                    evidence["extraction"]["features"][0]["evidence"][0]["image_index"] = 1
                elif change == "restricted":
                    evidence["extraction"]["functions"][0]["fact"] = "水洗"
                    options["sources"][DETAIL_SLOTS[1]] = "不能水洗"
                    evidence["sources"] = dict(options["sources"])
                elif change == "long":
                    text = "圆形按键" * 4
                    evidence["extraction"]["features"][0]["fact"] = text
                    options["sources"][DETAIL_SLOTS[0]] = text
                    evidence["sources"] = dict(options["sources"])
                with patch(
                    "app.generation.detail_content.product_image_generation_lock", return_value=nullcontext(),
                ), patch(
                    "app.generation.detail_content.vision_request_slot", return_value=nullcontext(),
                ), patch("app.generation.detail_content.http_json", return_value={
                    "output_text": json.dumps({"slots": {slot: [] for slot in DETAIL_SLOTS}}),
                }) as request:
                    plan = prepare_detail_content_plan(**options)
                request.assert_called_once()
                self.assertNotEqual(plan.get("provider"), "processing_evidence")

    def test_cleared_fields_are_not_restored_and_cancellation_still_works(self):
        with TemporaryDirectory() as directory:
            options = self._options(Path(directory))
            with patch(
                "app.generation.detail_content.product_image_generation_lock", return_value=nullcontext(),
            ), patch("app.generation.detail_content.http_json") as request:
                with self.assertRaises(ImageGenerationCancelled):
                    prepare_detail_content_plan(**options, cancel_check=lambda: True)
                options["sources"] = dict.fromkeys(DETAIL_SLOTS, "")
                plan = prepare_detail_content_plan(**options)
            request.assert_not_called()
            self.assertEqual(plan["mode"], "no_source_facts")
            self.assertFalse(any(plan["slots"].values()))
