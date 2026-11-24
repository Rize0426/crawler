"""Product preparation rules and durable stage reuse, with no paid API calls."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from unittest.mock import Mock
from types import SimpleNamespace
from uuid import uuid4

from fastapi import HTTPException, UploadFile
from io import BytesIO
from PIL import Image
from pydantic import ValidationError

from app.domain.contracts import FieldSource, ProductDraft, SourceField
from app.http_client import HttpRequestError
from app.product_processing import ProductExtraction, build_draft, extract_product, prepare_product, size_price
from app.product_processing import image_asset
from app.product_processing import EXTRACTION_VERSION
from app.domain.contracts import AssetRole, StepStatus
from app.pipeline.context import context_from_product
from app.pipeline.stages import generate_images
from app.api import import_routes as routes
from app.api import batch_workflow_routes as workflow_routes
from app.generation.rate_limit import ImageGenerationCancelled
from app.worker import actors
from app.export.copy_adapter import adapt_listing_for_template
from app.api import product_routes
from app.api.schemas import ProductPatch
from tests import test_web_contracts as contracts


def extraction():
    return {
        "product_name": "小狗护食员", "dimensions_mm": [75, 62, 65],
        "dimension_evidence": "约75×62×65mm", "dominant_color": "焦糖棕",
        "component_colors": ["奶油白", "焦糖棕", "饼干黄", "炭黑"],
        "design_inspiration": "小狗守护饼干", "function": "按下骨头前爪转动，松手复位；待打样验证",
        "same_product": True, "subject": {
            "image_index": 0, "bbox": [.4, .05, .95, .45],
            "description": "含底座、饼干和骨头的完整小狗摆件，保留层纹",
        },
    }


def template_extraction():
    return {
        **extraction(),
        "title_block": {
            "image_index": 0, "bbox": [.02, .4, .7, .45], "text": "11/02 小狗护食员",
            "spans": [{"text": "11/02 小狗护食员", "font_height": .04}],
        },
        "action_story": {
            "image_index": 0, "bbox": [.5, .7, .98, .95],
            "text": "动作故事\n按下骨头\n前爪转动\n松手复位",
            "steps": [
                {"caption": "按下骨头", "fact": "按压前方骨头造型按键"},
                {"caption": "前爪转动", "fact": "前爪随之转动"},
                {"caption": "松手复位", "fact": "松手后复位"},
            ],
        },
    }


def semantic_extraction():
    previous = template_extraction()
    story = previous["action_story"]
    return {
        **extraction(), "extraction_profile": EXTRACTION_VERSION,
        "toy_type": "按压互动摆件", "main_image_subtitle": "创意按压摆件",
        "title_block": {**previous["title_block"], "selected_text": "小狗护食员", "confidence": .95},
        "regions": [
            {**extraction()["subject"], "role": "product_view"},
            {**previous["title_block"], "role": "product_name"},
        ],
        "features": [{
            "kind": "structure", "fact": "底座包含骨头造型按键",
            "evidence": [{
                "image_index": 0, "bbox": [.4, .05, .95, .45], "kind": "visual",
                "observation": "小狗前方底座上有骨头造型按键", "confidence": .9,
            }],
        }],
        "functions": [], "colors": [],
        "action_sequences": [{
            "image_index": 0, "bbox": story["bbox"], "heading": "玩法演示",
            "text": story["text"].replace("动作故事", "玩法演示"),
            "steps": [{
                **step, "trigger": step["caption"] if index == 0 else "",
                "affected_part": "骨头按键" if index == 0 else "前爪",
                "movement": step["fact"],
                "evidence": [{
                    "image_index": 0, "bbox": story["bbox"], "kind": "printed",
                    "text": step["caption"], "confidence": .95,
                }],
            } for index, step in enumerate(story["steps"])],
        }],
        "review_issues": [], "refinement_requests": [],
    }


class ProductProcessingTests(TestCase):
    def test_partial_action_evidence_keeps_confirmed_steps_in_original_order(self):
        raw = semantic_extraction()
        raw["action_sequences"][0]["steps"][1]["evidence"][0]["confidence"] = .2
        facts = ProductExtraction.model_validate(raw)
        steps = facts.action_sequences[0].confirmed_steps()
        self.assertEqual([step.caption for step in steps], ["按下骨头", "松手复位"])
        self.assertIn("按压前方骨头造型按键", facts.function)
        self.assertIn("松手后复位", facts.function)
        self.assertNotIn("前爪随之转动", facts.function)

    def test_detail_purpose_alias_still_requires_accepted_feature_evidence(self):
        raw = semantic_extraction()
        raw["features"][0]["purpose"] = "detail"
        facts = ProductExtraction.model_validate(raw)
        self.assertEqual(facts.features[0].purpose, "distinctive")
        self.assertTrue(facts.feature_selection[0].selected)
        raw["features"][0]["evidence"][0]["confidence"] = .2
        facts = ProductExtraction.model_validate(raw)
        self.assertFalse(facts.feature_selection[0].selected)

    def test_import_lock_does_not_block_other_batches_or_the_other_entry(self):
        batch = uuid4()
        digest = "a" * 64
        key = actors._import_lock_key(batch, "loose_group", digest)
        self.assertEqual(key, actors._import_lock_key(batch, "zip", digest))
        self.assertNotEqual(key, actors._import_lock_key(uuid4(), "loose_group", digest))
        self.assertNotEqual(key, actors._import_lock_key(batch, "product_processing", digest))
        self.assertNotEqual(key, actors._import_lock_key(batch, "loose_group", "b" * 64))

    def test_shared_main_cache_reuses_same_source_but_rejects_corruption_and_model_change(self):
        from app.product_processing import shared_main_cache, cache_product_main, restore_product_main

        with TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.png"
            Image.new("RGB", (50, 50), "white").save(source)
            facts = ProductExtraction.model_validate(extraction())
            config = {"IMAGE_AI_MODEL": "image-primary", "IMAGE_AI_BASE_URL": "https://image.invalid/v1"}
            cache = shared_main_cache(root / "batches/a/imports/one/prepared", [source], facts, config)
            same = shared_main_cache(root / "batches/b/imports/two/prepared", [source], facts, config)
            self.assertEqual(cache, same)
            changed = shared_main_cache(root / "batches/b/imports/two/prepared", [source], facts,
                                        {**config, "IMAGE_AI_MODEL": "image-next"})
            self.assertNotEqual(cache, changed)
            cache_product_main(cache, source)
            self.assertEqual(restore_product_main(same, root / "copy.jpg")["attempts"], 0)
            (cache / "main.jpg").write_bytes(b"broken")
            self.assertIsNone(restore_product_main(same, root / "copy.jpg"))
            self.assertIsNone(shared_main_cache(root / "isolated/prepared", [source], facts, config))

    def test_valid_extraction_in_preparation_envelope_keeps_all_fact_validation(self):
        from app.product_processing import _validated_extraction
        from tests.test_unified_preparation import bundle

        raw = semantic_extraction()
        wrapped = {"preparation": {**raw, **bundle()}}
        response = {"choices": [{"message": {"content": json.dumps(wrapped, ensure_ascii=False)}}]}
        facts = _validated_extraction(response, 1)
        self.assertEqual(facts.product_name, "小狗护食员")
        self.assertIn("publication", facts.preparation)
        wrapped["preparation"]["subject"]["image_index"] = 5
        with self.assertRaises(ValueError):
            _validated_extraction({"choices": [{"message": {"content": json.dumps(wrapped)}}]}, 1)

    def test_prompt_schema_omits_derived_fields_and_unreferenced_legacy_types(self):
        from app.product_processing import extraction_prompt_schema

        schema = extraction_prompt_schema()
        self.assertFalse({"action_story", "feature_selection", "function_evidence"} & schema["properties"].keys())
        self.assertNotIn("ActionStoryBlock", schema["$defs"])
        self.assertIn("action_sequences", schema["properties"])
        self.assertIn("FieldEvidence", schema["$defs"])

    def test_facts_misnested_in_detail_plans_require_unique_complete_valid_extraction(self):
        from app.product_processing import _validated_extraction
        from tests.test_unified_preparation import bundle

        raw = semantic_extraction()
        preparation = bundle()
        preparation["detail_plans"].update(raw)
        wrapped = {"preparation": preparation}

        def validate():
            return _validated_extraction({"choices": [{"message": {"content": json.dumps(wrapped)}}]}, 1)

        facts = validate()
        self.assertEqual(facts.product_name, raw["product_name"])
        self.assertEqual(set(facts.preparation["detail_plans"]), {"en", "zh-CN"})
        wrapped["facts"] = raw
        with self.assertRaises(ValidationError):
            validate()
        wrapped.pop("facts")
        preparation["detail_plans"]["subject"]["image_index"] = 5
        with self.assertRaises(ValueError):
            validate()
        preparation["detail_plans"]["subject"]["image_index"] = 0
        preparation["detail_plans"].pop("product_name")
        with self.assertRaises(ValidationError):
            validate()

    def test_clean_original_reuse_requires_single_view_and_white_background(self):
        from app.product_processing import reuse_clean_main

        with TemporaryDirectory() as directory:
            source = Path(directory) / "input.png"
            output = Path(directory) / "white.jpg"
            Image.new("RGB", (100, 100), "white").save(source)
            raw = semantic_extraction()
            raw["regions"] = [raw["regions"][0]]
            facts = ProductExtraction.model_validate(raw)
            self.assertEqual(reuse_clean_main([source], facts, output)["attempts"], 0)
            self.assertTrue(output.is_file())
            self.assertIsNone(reuse_clean_main([source], ProductExtraction.model_validate(semantic_extraction()), output))
            Image.new("RGB", (100, 100), "black").save(source)
            self.assertIsNone(reuse_clean_main([source], facts, output))

    def test_processing_subtitle_uses_model_classification_and_preserves_user_values(self):
        for toy_type, subtitle in (
            ("按压互动摆件", "创意按压摆件"), ("旋钮玩具", "创意旋钮玩具"),
            ("旋转摆件", "创意旋转摆件"), ("滑动玩具", "创意滑动玩具"),
            ("类型待确认", "创意玩具"),
        ):
            with self.subTest(toy_type=toy_type):
                facts = ProductExtraction.model_validate({
                    **semantic_extraction(), "toy_type": toy_type, "main_image_subtitle": subtitle,
                })
                draft = build_draft(facts)
                self.assertEqual(draft.main_image_subtitle.value, subtitle)
                self.assertEqual(draft.main_image_subtitle.source, FieldSource.VISION)
                self.assertEqual(draft.main_image_subtitle.source_file, "product_processing")
                self.assertEqual(draft.form_data["toy_type"], toy_type)
                self.assertEqual(draft.form_data["_processing_extraction"]["main_image_subtitle"], subtitle)
                legacy_default = ProductDraft(main_image_subtitle=SourceField(value="创意按压摆件"))
                self.assertEqual(build_draft(facts, legacy_default).main_image_subtitle.value, subtitle)
                for value in ("手工副标题", "", None):
                    manual = ProductDraft(main_image_subtitle=SourceField(value=value, source=FieldSource.MANUAL))
                    self.assertEqual(build_draft(facts, manual).main_image_subtitle.value, value)
                existing = ProductDraft(main_image_subtitle=SourceField(value="已有副标题", source=FieldSource.VISION))
                self.assertEqual(build_draft(facts, existing).main_image_subtitle.value, "已有副标题")

    def test_legacy_extraction_without_toy_type_has_no_invented_pressing_subtitle(self):
        facts = ProductExtraction.model_validate(extraction())
        draft = build_draft(facts)
        self.assertEqual(facts.toy_type, "")
        self.assertEqual(draft.main_image_subtitle.value, "创意玩具")
        self.assertEqual(draft.main_image_subtitle.source, FieldSource.DEFAULT)

    def test_action_quote_mismatch_preserves_fields_with_review_without_retry(self):
        with TemporaryDirectory() as directory:
            source = Path(directory) / "reference.jpg"
            Image.new("RGB", (100, 100), "white").save(source)
            invalid = semantic_extraction()
            invalid["action_sequences"][0]["steps"][0]["evidence"].append({
                "image_index": 0, "bbox": [.5, .7, .98, .95], "kind": "printed",
                "text": "动作原文之外的引用", "confidence": .95,
            })
            with patch("app.product_processing.vision_request_slot"), patch(
                "app.product_processing.http_json", return_value={"id": "first", "output_text": json.dumps(invalid)},
            ) as request, patch(
                "app.product_processing.verify_printed_title", return_value={"status": "matched"},
            ):
                result = extract_product([source], {
                    "AIHUB_IMAGE_BASE_URL": "https://test.invalid/v1", "AIHUB_IMAGE_API_KEY": "test",
                })
            request.assert_called_once()
            self.assertEqual(result["facts"]["dimensions_mm"], [75, 62, 65])
            self.assertEqual(result["facts"]["main_image_subtitle"], "创意按压摆件")
            self.assertEqual(result["facts"]["action_sequences"][0]["steps"][0]["evidence"][1]["text"],
                             "动作原文之外的引用")
            facts = ProductExtraction.model_validate(result["facts"])
            draft = build_draft(facts)
            self.assertNotIn("按压前方骨头造型按键", facts.function)
            self.assertIn("前爪随之转动", facts.function)
            self.assertIn("需人工确认", draft.form_data["attributes"])
            self.assertTrue(any("原文引用" in issue.reason for issue in facts.review_issues))
            self.assertEqual(len(facts.review_issues), 1)
            self.assertEqual(len(result["diagnostics"]["requests"]), 1)

    def test_action_caption_mismatch_is_pending_instead_of_blocking(self):
        with TemporaryDirectory() as directory:
            source = Path(directory) / "reference.jpg"
            Image.new("RGB", (100, 100), "white").save(source)
            invalid = semantic_extraction()
            invalid["action_sequences"][0]["steps"][0]["caption"] = "不是原文"
            with patch("app.product_processing.vision_request_slot"), patch(
                "app.product_processing.http_json", return_value={"output_text": json.dumps(invalid)},
            ) as request:
                result = extract_product([source], {
                    "AIHUB_IMAGE_BASE_URL": "https://test.invalid/v1", "AIHUB_IMAGE_API_KEY": "test",
                })
            request.assert_called_once()
            self.assertEqual(result["facts"]["action_sequences"][0]["steps"][0]["caption"], "不是原文")
            self.assertNotIn("按压前方骨头造型按键", result["facts"]["function"])
            self.assertIn("前爪随之转动", result["facts"]["function"])
            self.assertTrue(any("需人工确认" in issue["reason"] for issue in result["facts"]["review_issues"]))

    def test_round_dimensions_fill_equal_axes_and_choose_smallest_state_height(self):
        for dimensions in ([None, 80, 95], [80, None, 95], [80, 80, 95]):
            with self.subTest(dimensions=dimensions):
                evidence = "圆形底座宽8cm；松开高度9.5cm；按压后高度6.2cm"
                facts = ProductExtraction.model_validate({
                    **semantic_extraction(), "dimensions_mm": dimensions,
                    "footprint_shape": "round", "height_states_mm": [95, 62],
                    "dimension_evidence": evidence,
                })
                self.assertEqual(facts.dimensions_mm, (80, 80, 62))
                draft = build_draft(facts)
                self.assertEqual([draft.product_length.value, draft.product_width.value,
                                  draft.product_height.value], [80, 80, 62])
                self.assertEqual(draft.form_data["dimension_details"], evidence)
                self.assertEqual(facts.height_states_mm, [95, 62])
                self.assertEqual(ProductExtraction.model_validate(facts.model_dump()).dimensions_mm, (80, 80, 62))

    def test_dimension_normalization_never_invents_missing_nonround_axes_or_overwrites_manual(self):
        for shape in ("other", "unknown"):
            facts = ProductExtraction.model_validate({
                **semantic_extraction(), "dimensions_mm": [None, 80, 95], "footprint_shape": shape,
            })
            self.assertEqual(facts.dimensions_mm, (None, 80, 95))
        facts = ProductExtraction.model_validate({
            **semantic_extraction(), "dimensions_mm": [None, 80, 95], "footprint_shape": "round",
            "height_states_mm": [95, 62],
        })
        draft = ProductDraft(product_length=SourceField(value=90, source=FieldSource.MANUAL),
                             product_height=SourceField(value=70, source=FieldSource.MANUAL))
        build_draft(facts, draft)
        self.assertEqual(draft.product_length.value, 90)
        self.assertEqual(draft.product_width.value, 80)
        self.assertEqual(draft.product_height.value, 70)
        unsupported = ProductExtraction.model_validate({
            **facts.model_dump(), "dimension_evidence": "",
        })
        self.assertEqual(unsupported.dimensions_mm, (None, None, None))

    def test_model_round_dimensions_reach_form_with_complete_original_details(self):
        with TemporaryDirectory() as directory:
            source = Path(directory) / "reference.jpg"
            Image.new("RGB", (100, 100), "white").save(source)
            payload = {
                **semantic_extraction(), "dimensions_mm": [None, 80, 95], "footprint_shape": "round",
                "height_states_mm": [95, 62], "dimension_evidence": "圆形，宽80mm；按压前高95mm，按压后高62mm",
            }
            with patch("app.product_processing.vision_request_slot"), patch(
                "app.product_processing.http_json", return_value={"output_text": json.dumps(payload)},
            ) as request:
                result = extract_product([source], {
                    "AIHUB_IMAGE_BASE_URL": "https://test.invalid/v1", "AIHUB_IMAGE_API_KEY": "test",
                })
            request.assert_called_once()
            draft = build_draft(ProductExtraction.model_validate(result["facts"]))
            self.assertEqual([draft.product_length.value, draft.product_width.value, draft.product_height.value], [80, 80, 62])
            self.assertEqual(draft.form_data["dimension_details"], payload["dimension_evidence"])

    def test_action_crop_is_source_linked_and_removed_when_original_is_removed(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            original = root / "original.jpg"
            Image.new("RGB", (500, 500), "white").save(original)

            def generate(_config, _prompt, output, _reference, **kwargs):
                Image.new("RGB", (480, 480), "white").save(output)
                return {"ok": True}

            with patch("app.product_processing.extract_product", return_value={"facts": template_extraction()}), patch(
                "app.product_processing.generate_product_main_image", side_effect=generate,
            ):
                draft = prepare_product([original], root / "prepared", {})
            evidence = draft.form_data["_processing_action_reference"]
            self.assertTrue(Path(evidence["path"]).is_file())
            context = context_from_product(draft, root / "output", template_key="douyin-miaoshou-v1", image_text_language="zh-CN")
            self.assertEqual(context.action_reference_images, [Path(evidence["path"])])
            self.assertIn("前爪随之转动", context.action_reference_facts)
            draft.assets = [asset for asset in draft.assets if str(asset.id) != evidence["original_asset_id"]]
            context = context_from_product(draft, root / "output", template_key="douyin-miaoshou-v1", image_text_language="zh-CN")
            self.assertEqual(context.action_reference_images, [])

    def test_partial_action_crop_excludes_unconfirmed_state_pixels(self):
        for overlap in (False, True):
            with self.subTest(overlap=overlap), TemporaryDirectory() as directory:
                root = Path(directory)
                original = root / "original.png"
                source = Image.new("RGB", (600, 600), "white")
                regions = [(.05, .65, .3, .9), (.35, .65, .6, .9), (.65, .65, .9, .9)]
                for bounds, color in zip(regions, ("red", "lime", "blue")):
                    source.paste(color, tuple(int(value * 600) for value in bounds))
                source.save(original)
                raw = semantic_extraction()
                steps = raw["action_sequences"][0]["steps"]
                for index, step in enumerate(steps):
                    bounds = [0, .6, 1, .95] if overlap and index == 1 else regions[index]
                    step["evidence"][0]["bbox"] = bounds
                    step["evidence"].append({
                        "image_index": 0, "bbox": bounds, "kind": "visual",
                        "observation": "原图对应的动作状态", "confidence": .95,
                    })
                for evidence in steps[1]["evidence"]:
                    evidence["confidence"] = .2

                def generate(_config, _prompt, output, _reference, **kwargs):
                    Image.new("RGB", (480, 480), "white").save(output)
                    return {"ok": True}

                with patch("app.product_processing.extract_product", return_value={"facts": raw}), patch(
                    "app.product_processing.generate_product_main_image", side_effect=generate,
                ):
                    draft = prepare_product([original], root / "prepared", {})
                reference = draft.form_data.get("_processing_action_reference")
                if overlap:
                    self.assertIsNone(reference)
                    continue
                self.assertEqual(reference["facts"], ["按压前方骨头造型按键", "松手后复位"])
                with Image.open(reference["path"]) as crop:
                    self.assertEqual(crop.size, (150, 300))
                    self.assertGreater(crop.getpixel((75, 75))[0], 240)
                    self.assertGreater(crop.getpixel((75, 225))[2], 240)
                    self.assertFalse(any(green > 200 and red < 100 and blue < 100
                                         for red, green, blue in crop.getdata()))

    def test_import_save_strips_processing_action_marker(self):
        db = Mock()
        draft = ProductDraft(form_data={"_processing_action_reference": {"source": "product_processing"}})
        with patch("app.api.service.sync_product_children"):
            actors._save_product(db, uuid4(), draft)
        self.assertNotIn("_processing_action_reference", draft.form_data)

    def test_template_blocks_override_inferred_name_and_function(self):
        payload = {
            **template_extraction(), "product_name": "小狗食物容器",
            "function": "可用于储存食品", "function_evidence": "根据商品名推断",
        }
        facts = ProductExtraction.model_validate(payload)
        self.assertEqual(facts.product_name, "小狗护食员")
        self.assertEqual(facts.function, "按压前方骨头造型按键；前爪随之转动；松手后复位")
        self.assertEqual(facts.function_evidence, payload["action_story"]["text"])
        draft = build_draft(facts)
        self.assertEqual(draft.title.value, "3D打印小狗护食员")
        self.assertEqual(draft.main_image_title.value, "小狗护食员")
        self.assertIn(f"功能：{facts.function}", draft.form_data["attributes"])
        self.assertNotIn("储存食品", draft.form_data["attributes"])

    def test_largest_title_removes_numeric_prefix_but_preserves_raw_evidence(self):
        for title in (
            "10/30 仓鼠存钱认真", "10 / 30仓鼠存钱认真", "2026/10/30 仓鼠存钱认真",
            "10-30 仓鼠存钱认真", "10.30 仓鼠存钱认真",
            "48 仓鼠存钱认真", "48、仓鼠存钱认真", "48. 仓鼠存钱认真",
        ):
            payload = template_extraction()
            payload["title_block"]["text"] = title
            payload["title_block"]["spans"][0]["text"] = title
            with self.subTest(title=title):
                facts = ProductExtraction.model_validate(payload)
                self.assertEqual(facts.product_name, "仓鼠存钱认真")
                self.assertEqual(facts.title_block.text, title)
        for title in ("3D打印小狗护食员", "360度旋转摆件", "3.5mm模型", "小狗护食员2号"):
            payload = template_extraction()
            payload["title_block"]["text"] = title
            payload["title_block"]["spans"][0]["text"] = title
            with self.subTest(title=title):
                self.assertEqual(ProductExtraction.model_validate(payload).product_name, title)
        payload = template_extraction()
        payload["title_block"]["text"] = "10/30"
        payload["title_block"]["spans"][0]["text"] = "10/30"
        with self.assertRaises(ValidationError):
            ProductExtraction.model_validate(payload)

    def test_title_uses_font_size_instead_of_entire_row_or_separator_position(self):
        cases = (
            (
                "10/30 仓鼠存钱认真 | 存了，又看看；看看，又存了。",
                [("10/30 ", .06), ("仓鼠存钱认真", .04), ("|", .025),
                 ("存了，又看看；看看，又存了。", .018)],
                "仓鼠存钱认真",
            ),
            (
                "11/02 小狗护食员 按一下，看一看",
                [("11/02 ", .06), ("小狗护食员", .04), (" 按一下，看一看", .018)],
                "小狗护食员",
            ),
            (
                "桌面互动玩具｜河狸盖个章",
                [("桌面互动玩具", .018), ("｜", .025), ("河狸盖个章", .04)],
                "河狸盖个章",
            ),
            (
                "仓鼠存钱\n认真 | 存了，又看看",
                [("仓鼠存钱", .04), ("认真", .04), ("|", .025), ("存了，又看看", .018)],
                "仓鼠存钱认真",
            ),
            (
                "河狸 盖个章 小小互动",
                [("河狸 ", .04), ("盖个章", .0395), (" 小小互动", .03)],
                "河狸 盖个章",
            ),
        )
        for raw, spans, expected in cases:
            payload = template_extraction()
            payload["title_block"].update(
                text=raw, spans=[{"text": text, "font_height": height} for text, height in spans],
            )
            with self.subTest(raw=raw):
                facts = ProductExtraction.model_validate(payload)
                self.assertEqual(facts.product_name, expected)
                self.assertEqual(facts.title_block.text, raw)
                draft = build_draft(facts)
                self.assertEqual(draft.main_image_title.value, expected)
                self.assertEqual(draft.title.value, "3D打印" + expected)

    def test_title_rejects_invented_spans_or_invalid_font_heights(self):
        for span in (
            {"text": "模型另起的名称", "font_height": .04},
            {"text": "小狗护食员", "font_height": 0},
            {"text": "小狗护食员", "font_height": float("nan")},
            {"text": "小狗护食员", "font_height": float("inf")},
        ):
            payload = template_extraction()
            payload["title_block"]["spans"] = [span]
            with self.subTest(span=span), self.assertRaises(ValidationError):
                ProductExtraction.model_validate(payload)

    def test_legacy_cache_without_blocks_keeps_existing_fields(self):
        facts = ProductExtraction.model_validate(extraction())
        self.assertIsNone(facts.title_block)
        self.assertIsNone(facts.action_story)
        self.assertEqual(facts.product_name, extraction()["product_name"])
        self.assertEqual(facts.function, extraction()["function"])

    def test_rejects_invalid_template_bounds_and_out_of_panel_captions(self):
        for bbox in ([0, 0, float("nan"), 1], [0, 0, 1.1, 1], [.5, .1, .4, .2]):
            with self.subTest(bbox=bbox), self.assertRaises(ValidationError):
                ProductExtraction.model_validate({
                    **template_extraction(), "title_block": {
                        **template_extraction()["title_block"], "bbox": bbox,
                    },
                })
        story = template_extraction()["action_story"]
        for step in (
            {"caption": "其他分块中的文案", "fact": "新增功能"},
            {"caption": "按下骨头", "fact": " "},
        ):
            with self.subTest(step=step), self.assertRaises(ValidationError):
                ProductExtraction.model_validate({
                    **template_extraction(), "action_story": {**story, "steps": [step]},
                })
        with self.assertRaises(ValidationError):
            ProductExtraction.model_validate({
                **template_extraction(), "action_story": {
                    **story, "text": story["text"].replace("动作故事", "结构概念"),
                },
            })

    def test_new_request_without_supported_functions_discards_inferred_function(self):
        with TemporaryDirectory() as directory:
            image = Path(directory) / "reference.jpg"
            Image.new("RGB", (100, 100), "white").save(image)
            payload = {
                **semantic_extraction(), "action_sequences": [],
                "function": "由名称推断的用途", "function_evidence": "其他分块",
            }
            with patch("app.product_processing.vision_request_slot"), patch(
                "app.product_processing.http_json", return_value={"output_text": json.dumps(payload)},
            ), patch("app.product_processing.verify_printed_title", return_value={"status": "matched"}):
                result = extract_product([image], {
                    "AIHUB_IMAGE_BASE_URL": "https://test.invalid/v1", "AIHUB_IMAGE_API_KEY": "test",
                })
            self.assertEqual(result["facts"]["function"], "")
            self.assertEqual(result["facts"]["function_evidence"], "")
            self.assertEqual(result["facts"]["product_name"], "小狗护食员")
            self.assertEqual(result["extraction_version"], EXTRACTION_VERSION)

    def test_new_request_requires_semantic_contract_and_valid_evidence_indices(self):
        with TemporaryDirectory() as directory:
            image = Path(directory) / "reference.jpg"
            Image.new("RGB", (100, 100), "white").save(image)
            cases = [template_extraction(), {**semantic_extraction(), "regions": []}]
            for key in ("toy_type", "main_image_subtitle"):
                payload = semantic_extraction()
                payload.pop(key)
                cases.append(payload)
            payload = semantic_extraction()
            payload["dimensions_mm"] = [-1, 62, 65]
            cases.append(payload)
            for key in ("title_block", "subject"):
                payload = semantic_extraction()
                payload[key]["image_index"] = 1
                cases.append(payload)
            payload = semantic_extraction()
            payload["features"][0]["evidence"][0]["image_index"] = 1
            cases.append(payload)
            payload = semantic_extraction()
            payload["action_sequences"][0]["steps"][0]["evidence"][0]["image_index"] = 1
            cases.append(payload)
            for payload in cases:
                with self.subTest(payload=payload), patch(
                    "app.product_processing.vision_request_slot",
                ), patch(
                    "app.product_processing.http_json", return_value={"output_text": json.dumps(payload)},
                ), self.assertRaisesRegex(ValueError, "PRODUCT_EXTRACTION_FAILED"):
                    extract_product([image], {
                        "AIHUB_IMAGE_BASE_URL": "https://test.invalid/v1", "AIHUB_IMAGE_API_KEY": "test",
                    })

    def test_cancelled_import_does_not_block_batch_validation(self):
        db = Mock()
        db.scalars.return_value.all.side_effect = [[SimpleNamespace(status="cancelled")], []]
        with patch.object(routes, "_owned_batch", return_value=SimpleNamespace(status="draft")):
            with self.assertRaises(HTTPException) as caught:
                workflow_routes.run_batch(uuid4(), None, db, "test")
        # It reaches product validation instead of the 409 import-in-progress gate.
        self.assertEqual(caught.exception.status_code, 422)

    def test_cancel_endpoint_is_idempotent_and_rejects_completed_tasks(self):
        for status in ("pending", "parsing", "waiting_rate_limit", "cancelled"):
            with self.subTest(status=status):
                record = SimpleNamespace(status=status, summary={}, next_retry_at="future")
                db = Mock()
                db.scalar.return_value = record
                with patch.object(routes, "_owned_batch"):
                    result = routes.cancel_product_processing(uuid4(), uuid4(), db, "test")
                self.assertEqual(record.status, "cancelled")
                self.assertIn("取消", result.message)
                if status != "cancelled":
                    self.assertIsNone(record.next_retry_at)
                    db.commit.assert_called_once()
        db = Mock()
        db.scalar.return_value = SimpleNamespace(status="completed")
        with patch.object(routes, "_owned_batch"):
            with self.assertRaises(HTTPException) as caught:
                routes.cancel_product_processing(uuid4(), uuid4(), db, "test")
        self.assertEqual(caught.exception.status_code, 409)
        db.commit.assert_not_called()

    def test_cancel_before_extraction_never_calls_models(self):
        with TemporaryDirectory() as directory, patch(
            "app.product_processing.extract_product",
        ) as extract, patch("app.product_processing.generate_product_main_image") as generate:
            with self.assertRaises(ImageGenerationCancelled):
                prepare_product([], Path(directory), {}, cancel_check=lambda: True)
            extract.assert_not_called()
            generate.assert_not_called()

    def test_cancel_after_extraction_keeps_cache_and_skips_image(self):
        with TemporaryDirectory() as directory, patch(
            "app.product_processing.extract_product", return_value={"facts": extraction(), "model": "test"},
        ), patch("app.product_processing.generate_product_main_image") as generate:
            root = Path(directory)
            with self.assertRaises(ImageGenerationCancelled):
                prepare_product([], root, {}, cancel_check=Mock(side_effect=[False, True]))
            self.assertTrue((root / "extraction.json").is_file())
            generate.assert_not_called()

    def test_cancel_during_model_call_never_fills_assets(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            original = root / "input.jpg"
            Image.new("RGB", (500, 500), "white").save(original)
            state = {"cancelled": False}

            def generate(_config, _prompt, output, _reference, **kwargs):
                self.assertIsNotNone(kwargs["cancel_check"])
                Image.new("RGB", (480, 480), "white").save(output)
                state["cancelled"] = True
                return {"ok": True}

            with patch("app.product_processing.extract_product", return_value={
                "facts": extraction(), "model": "test",
            }), patch("app.product_processing.generate_product_main_image", side_effect=generate):
                with self.assertRaises(ImageGenerationCancelled):
                    prepare_product([original], root / "prepared", {}, cancel_check=lambda: state["cancelled"])
            cached = json.loads((root / "prepared" / "draft.json").read_text(encoding="utf-8"))
            self.assertEqual(cached["assets"], [])
            self.assertTrue((root / "prepared" / "image-result.json").is_file())

    def test_cancelled_record_cannot_be_saved_after_processing(self):
        with TemporaryDirectory() as directory:
            record = SimpleNamespace(id=uuid4(), batch_id=uuid4(), status="cancelled")
            batch = SimpleNamespace(template_key="douyin-miaoshou-v1", status="draft", cancel_requested_at=None)
            db = Mock()
            db.get.return_value = batch
            db.scalar.side_effect = [batch, record]
            with patch("app.product_processing.prepare_product", return_value=ProductDraft()), patch.object(
                actors, "load_dotenv", return_value={},
            ), patch.object(actors, "_save_product") as save:
                with self.assertRaises(ImageGenerationCancelled):
                    actors._prepare_uploaded_product(db, record, Path(directory), "a" * 64)
            save.assert_not_called()

    def test_only_processing_records_without_worker_locks_are_interrupted(self):
        for held in (False, True):
            db = Mock()
            db.bind.dialect.name = "postgresql"
            record = SimpleNamespace(
                batch_id=uuid4(), kind="product_processing", status="parsing",
                summary={"content_sha256": "a" * 64},
            )
            db.scalars.return_value.all.return_value = [record]
            db.scalar.return_value = not held
            actors._fail_interrupted_product_imports(db)
            self.assertEqual(db.scalar.call_args.args[1], {
                "key": actors._import_lock_key(record.batch_id, record.kind, "a" * 64),
            })
            self.assertEqual(record.status, "parsing" if held else "failed")
            if not held:
                self.assertEqual(record.error_code, "PRODUCT_PROCESSING_INTERRUPTED")

    def test_processing_route_rejects_other_templates_and_import_spoofing(self):
        with patch.object(routes, "_owned_batch", return_value=SimpleNamespace(template_key="unsupported-template")):
            with self.assertRaises(HTTPException) as caught:
                routes.upload_product_processing(uuid4(), Mock(), "test", [], "single_product")
            self.assertEqual(caught.exception.status_code, 422)
        with self.assertRaises(HTTPException):
            routes.upload_import(uuid4(), Mock(), "test", [], "product_processing")

    def test_amazon_processing_route_accepts_both_grouping_modes(self):
        for mode in ("single_product", "per_image"):
            with self.subTest(mode=mode), patch.object(routes, "_owned_batch", return_value=SimpleNamespace(
                template_key="amazon-us-v1",
            )), patch.object(routes, "_enqueue_uploads", return_value={"accepted": True}) as enqueue:
                batch_id, db = uuid4(), Mock()
                self.assertEqual(routes.upload_product_processing(batch_id, db, "test", [], mode), {"accepted": True})
                enqueue.assert_called_once_with(batch_id, db, "test", [], "product_processing", mode)

    def test_amazon_draft_uses_template_fields_without_miaoshou_pricing_or_invented_values(self):
        facts = ProductExtraction.model_validate(semantic_extraction())
        draft = build_draft(facts, template_key="amazon-us-v1")
        self.assertEqual(draft.form_data["product_processing_profile"], "amazon-us-v1")
        for key in ("attributes", "design_inspiration", "feature_details", "function", "_processing_detail_sources"):
            self.assertNotIn(key, draft.form_data)
        self.assertTrue(draft.form_data["_processing_extraction"]["features"])
        self.assertTrue(draft.form_data["_processing_extraction"]["action_sequences"])
        self.assertEqual(draft.title.value, facts.product_name)
        self.assertEqual(draft.skus[0].spec_1.value, "color:" + facts.component_colors[0])
        self.assertEqual(draft.product_length.value, 75)
        self.assertIn(facts.function, draft.form_data["description_zh"])
        for value in (draft.category_id.value, draft.brand_id.value, draft.weight.value,
                      draft.skus[0].price.value, draft.skus[0].stock.value):
            self.assertIsNone(value)
        self.assertNotIn("pricing", draft.form_data)
        self.assertIsNone(draft.listing.english_title.value)

    def test_amazon_copy_adapter_validates_translated_title_and_reports_service_failure(self):
        draft = build_draft(ProductExtraction.model_validate(extraction()), template_key="amazon-us-v1")
        _, audit = adapt_listing_for_template(draft, "amazon-us-v1", {})
        self.assertFalse(audit["ok"])
        self.assertIn("_amazon_copy_error", draft.form_data)
        self.assertEqual(draft.form_data["title_zh"], extraction()["product_name"])
        self.assertIsNone(draft.listing.english_title.value)

        for title, valid in (("Too Short", False), ("3D Printed Dog Desk Ornament With Moving Front Paws", True)):
            with self.subTest(title=title):
                incoming = draft.model_copy(deep=True)
                incoming.listing.english_title.value = title
                with patch("app.export.copy_adapter.translate_missing_listing_fields", return_value=(
                    incoming, {"ok": True, "requested_fields": ["title"], "remaining_fields": []},
                )):
                    translated, result = adapt_listing_for_template(incoming, "amazon-us-v1", {})
                self.assertEqual(result["ok"], valid)
                self.assertEqual("_amazon_copy_error" in translated.form_data, not valid)

    def test_amazon_retranslation_saves_current_edits_and_preserves_server_processing_profile(self):
        _, record, draft, db = contracts.BatchFormRunTests().make_state()
        draft.form_data.update(product_processing_profile="amazon-us-v1", title_zh="桌面收纳盒")
        record.draft = draft.model_dump(mode="json")
        draft.form_data.pop("product_processing_profile")
        draft.category_id.value = "12345"
        draft.skus[0].price.value = 29.99
        with patch("app.config.load_dotenv", return_value={}), patch.object(product_routes, "sync_product_children"), patch(
            "app.export.copy_adapter.translate_missing_listing_fields",
            side_effect=lambda value, *_args, **_kwargs: (value, {"ok": True, "requested_fields": [], "remaining_fields": []}),
        ):
            result = product_routes.retranslate_product(record.id, ProductPatch(version=1, draft=draft), db, "test-user")
        self.assertTrue(db.committed)
        self.assertEqual(result.version, 2)
        self.assertEqual(result.category_id.value, "12345")
        self.assertEqual(result.skus[0].price.value, 29.99)
        self.assertEqual(result.form_data["product_processing_profile"], "amazon-us-v1")
        self.assertEqual(result.form_data["_publication_copy_audit"]["template_key"], "amazon-us-v1")

    def test_worker_routes_amazon_processing_to_english_adapter_and_exposes_review_issues(self):
        with TemporaryDirectory() as directory:
            record = SimpleNamespace(id=uuid4(), batch_id=uuid4(), status="parsing", summary={})
            batch = SimpleNamespace(template_key="amazon-us-v1", status="draft", cancel_requested_at=None)
            db = Mock()
            db.get.return_value = batch
            db.scalar.side_effect = [batch, record]
            payload = semantic_extraction()
            payload["action_sequences"][0]["steps"][0]["evidence"][0]["text"] = "需核对的动作原文"
            draft = build_draft(ProductExtraction.model_validate(payload), template_key="amazon-us-v1")
            draft.form_data["_amazon_copy_error"] = "Amazon 英文文案待核对"
            with patch("app.product_processing.prepare_product", return_value=draft) as prepare, patch.object(
                actors, "load_dotenv", return_value={},
            ), patch.object(actors, "adapt_listing_for_template", return_value=(draft, {"ok": False})) as adapt, patch.object(
                actors, "_save_product", return_value=SimpleNamespace(id=draft.id),
            ), patch.object(actors, "SessionLocal") as sessions:
                sessions.return_value.__enter__.return_value.scalar.return_value = record
                actors._prepare_uploaded_product_impl(db, record, Path(directory), "a" * 64)
            self.assertEqual(prepare.call_args.kwargs["template_key"], "amazon-us-v1")
            self.assertEqual(adapt.call_args.args[1], "amazon-us-v1")
            self.assertEqual(record.status, "completed")
            self.assertIn("Amazon 英文文案待核对", record.summary["vision"]["warnings"])
            self.assertTrue(any("需人工确认" in warning for warning in record.summary["vision"]["warnings"]))
            self.assertIn("类目 ID", record.summary["missing_fields"])
            db.commit.assert_called_once()

    def test_amazon_preparation_keeps_profile_and_reuses_checkpoints(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            original = root / "original.jpg"
            Image.new("RGB", (500, 500), "white").save(original)

            def generate(_config, _prompt, output, _reference, **kwargs):
                Image.new("RGB", (480, 480), "white").save(output)
                return {"ok": True}

            with patch("app.product_processing.extract_product", return_value={"facts": semantic_extraction()}) as extract, patch(
                "app.product_processing.generate_product_main_image", side_effect=generate,
            ) as generation:
                first = prepare_product([original], root / "prepared", {}, template_key="amazon-us-v1")
                second = prepare_product([original], root / "prepared", {}, template_key="amazon-us-v1")
            self.assertEqual(first.id, second.id)
            self.assertEqual(second.form_data["product_processing_profile"], "amazon-us-v1")
            self.assertEqual(second.assets[0].role, AssetRole.MAIN)
            self.assertEqual(len(second.assets), 2)
            context = context_from_product(second, root / "pipeline", template_key="amazon-us-v1", product_source="amazon")
            self.assertEqual(len(context.action_reference_images), 1)
            self.assertIn("前爪随之转动", context.action_reference_facts)
            extract.assert_called_once()
            generation.assert_called_once()

    def test_upload_modes_create_separate_tasks_and_reserve_capacity(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            settings = SimpleNamespace(
                storage_root=root, max_product_images=50, max_batch_products=20,
                max_upload_bytes=1000000, max_image_pixels=100000,
            )
            batch = SimpleNamespace(status="draft")

            def uploads():
                result = []
                for color in ("red", "blue"):
                    buffer = BytesIO()
                    Image.new("RGB", (50, 50), color).save(buffer, format="PNG")
                    buffer.seek(0)
                    result.append(UploadFile(buffer, filename=f"{color}.png"))
                return result

            for mode, count in (("single_product", 1), ("per_image", 2)):
                db = Mock()
                db.scalar.side_effect = [0, 0]
                db.scalars.return_value.all.return_value = []
                with patch.object(routes, "_owned_batch", return_value=batch), patch.object(
                    routes, "get_settings", return_value=settings,
                ), patch.object(routes.parse_import, "send") as send:
                    response = routes._enqueue_uploads(uuid4(), db, "test", uploads(), "product_processing", mode)
                self.assertEqual(len(response["import_ids"]), count)
                self.assertEqual(send.call_count, count)
                records = [call.args[0] for call in db.add.call_args_list]
                self.assertTrue(all(record.kind == "product_processing" for record in records))
                self.assertEqual([len(record.summary["filenames"]) for record in records], [2] if count == 1 else [1, 1])
            db = Mock()
            db.scalar.side_effect = [18, 1]
            with patch.object(routes, "_owned_batch", return_value=batch), patch.object(
                routes, "get_settings", return_value=settings,
            ):
                with self.assertRaises(HTTPException):
                    routes._enqueue_uploads(uuid4(), db, "test", uploads(), "product_processing", "per_image")
            db.add.assert_not_called()

    def test_six_image_plain_slot_reuses_prepared_main_without_model(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            main = root / "main.jpg"
            Image.new("RGB", (480, 480), "white").save(main)
            product = build_draft(ProductExtraction.model_validate(extraction()))
            product.assets = [image_asset(main, AssetRole.MAIN)]
            context = context_from_product(
                product, root / "pipeline", template_key="douyin-miaoshou-v1",
                image_text_language="zh-CN", requested_image_slot="00_product_main_plain",
            )
            with patch("app.config.load_dotenv", return_value={}), patch(
                "app.generation.images.generate_local_product_main_image",
            ) as generate, patch("app.vision.reference_service.ensure_generation_references") as references:
                result = generate_images(context)
            self.assertEqual(result.status, StepStatus.SUCCEEDED)
            self.assertTrue(result.data["images"][0]["reused_product_processing"])
            self.assertEqual(result.data["images"][0]["output"], str(main.resolve()))
            generate.assert_not_called()
            references.assert_not_called()

    def test_six_image_plain_slot_manual_retry_calls_image_model(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            main = root / "main.jpg"
            Image.new("RGB", (480, 480), "white").save(main)
            product = build_draft(ProductExtraction.model_validate(extraction()))
            product.assets = [image_asset(main, AssetRole.MAIN)]
            context = context_from_product(
                product, root / "pipeline", template_key="douyin-miaoshou-v1",
                image_text_language="zh-CN", requested_image_slot="00_product_main_plain",
                force_image_generation=True, image_task_attempt=2,
            )
            generated = root / "pipeline" / "images" / "00_product_main_plain.retry-2.jpg"
            generated.parent.mkdir(parents=True)

            def model_generate(_config, _prompt, output, input_image, **_kwargs):
                self.assertEqual(input_image.resolve(), main.resolve())
                self.assertNotEqual(output, main)
                Image.new("RGB", (480, 480), "white").save(output)
                return {"ok": True, "output": str(output.resolve()), "attempts": 1}

            with patch("app.config.load_dotenv", return_value={}), patch(
                "app.generation.images.generate_product_main_image", side_effect=model_generate,
            ) as model, patch(
                "app.generation.images.generate_local_product_main_image",
                side_effect=AssertionError("manual retry must not use local renderer"),
            ), patch("app.vision.reference_service.ensure_generation_references") as references:
                result = generate_images(context)

            self.assertEqual(result.status, StepStatus.SUCCEEDED)
            image = result.data["images"][0]
            self.assertTrue(image["ok"])
            self.assertNotIn("reused_product_processing", image)
            self.assertEqual(Path(image["output"]), generated.resolve())
            model.assert_called_once()
            references.assert_not_called()

    def test_price_boundaries_and_missing_axes(self):
        for sides, expected in (
            ((74, 65, 75), 12.99), ((75, 62, 65), 10.99), ((100, 50, 50), 8.99),
            ((150, 50, 50), 13.99), ((150.1, 50, 50), 13.99), ((1, 1, 1), .99),
            ((75, None, 65), None),
        ):
            with self.subTest(sides=sides):
                self.assertEqual(size_price(sides), expected)

    def test_prefix_single_color_and_fixed_inventory(self):
        for name in ("小狗护食员", "小狗护食员3D打印", "3d 打印小狗护食员"):
            facts = ProductExtraction.model_validate({**extraction(), "product_name": name})
            draft = build_draft(facts)
            self.assertEqual(draft.title.value, "3D打印小狗护食员")
            self.assertEqual(draft.product_length.value, 75)
            self.assertEqual(len(draft.skus), 1)
            self.assertEqual(draft.skus[0].sku_spec_name.value, "颜色")
            self.assertEqual(draft.skus[0].spec_1.value, "奶油白")
            self.assertEqual(draft.skus[0].stock.value, 100)
            self.assertIn("待打样验证", draft.form_data["attributes"])

    def test_existing_manual_fields_and_ids_survive(self):
        draft = ProductDraft()
        draft.title = SourceField(value="人工标题", source=FieldSource.MANUAL)
        draft.spu.value = "existing-spu"
        draft.skus[0].sku.value = "existing-sku"
        draft.skus[0].sku_spec_name = SourceField(value="款式", source=FieldSource.MANUAL)
        draft.skus[0].spec_1 = SourceField(value="手工款", source=FieldSource.MANUAL)
        draft.skus[0].stock.value = 17
        draft.form_data["attributes"] = "人工属性"
        result = build_draft(ProductExtraction.model_validate(extraction()), draft)
        self.assertEqual(result.title.value, "人工标题")
        self.assertEqual(result.spu.value, "existing-spu")
        self.assertEqual(result.skus[0].sku.value, "existing-sku")
        self.assertEqual(result.skus[0].sku_spec_name.value, "款式")
        self.assertEqual(result.skus[0].spec_1.value, "手工款")
        self.assertEqual(result.skus[0].stock.value, 17)
        self.assertEqual(result.form_data["attributes"], "人工属性")

    def test_reject_invalid_geometry_and_dimensions(self):
        for bounds in ([.9, .1, .4, .5], [0, 0, 2, 1], [0, 0, float("nan"), 1]):
            with self.assertRaises(ValidationError):
                ProductExtraction.model_validate({**extraction(), "subject": {
                    **extraction()["subject"], "bbox": bounds,
                }})
        with self.assertRaises(ValidationError):
            ProductExtraction.model_validate({**extraction(), "dimensions_mm": [-1, 62, 65]})

    def test_primary_model_only_and_reject_different_subjects(self):
        with TemporaryDirectory() as directory:
            image = Path(directory) / "reference.jpg"
            Image.new("RGB", (100, 100), "white").save(image)
            config = {"AIHUB_IMAGE_BASE_URL": "https://test.invalid/v1", "AIHUB_IMAGE_API_KEY": "test"}
            with patch("app.product_processing.vision_request_slot"), patch(
                "app.product_processing.http_json",
                return_value={"output_text": json.dumps(semantic_extraction())},
            ) as request:
                result = extract_product([image], config)
                self.assertEqual(result["model"], "gpt-5.6-terra")
                self.assertEqual(result["facts"]["title_block"]["selected_text"], "小狗护食员")
                self.assertIn("按下骨头", result["facts"]["function_evidence"])
                request.assert_called_once()
                self.assertEqual(request.call_args_list[0].kwargs["payload"]["model"], "gpt-5.6-terra")
                self.assertEqual(request.call_args_list[0].args[0], "https://test.invalid/v1/responses")
                self.assertIn("input", request.call_args_list[0].kwargs["payload"])
            with patch("app.product_processing.vision_request_slot"), patch(
                "app.product_processing.http_json",
                side_effect=HttpRequestError("unavailable", status_code=503),
            ) as request:
                with self.assertRaisesRegex(ValueError, "PRODUCT_EXTRACTION_FAILED: gpt-5.6-terra: HTTP 503"):
                    extract_product([image], {
                        **config, "AIHUB_PRODUCT_PROCESSING_FALLBACK_MODEL": "gpt-5.6-sol",
                    })
                request.assert_called_once()
            with patch("app.product_processing.vision_request_slot"), patch(
                "app.product_processing.http_json", return_value={"output_text": json.dumps({**extraction(), "same_product": False})},
            ) as request:
                with self.assertRaisesRegex(ValueError, "MULTIPLE_PRODUCTS"):
                    extract_product([image], config)
                self.assertEqual(request.call_count, 1)

    def test_independent_chat_service_endpoint(self):
        with TemporaryDirectory() as directory:
            image = Path(directory) / "reference.jpg"
            Image.new("RGB", (100, 100), "white").save(image)
            for endpoint, style in (
                ("https://product.invalid/v1/chat/completions/", ""),
                ("https://product.invalid/v1", "chat_completions"),
            ):
                with self.subTest(endpoint=endpoint):
                    config = {
                        "AIHUB_IMAGE_BASE_URL": "https://images.invalid/v1",
                        "AIHUB_IMAGE_API_KEY": "image-key",
                        "AIHUB_PRODUCT_PROCESSING_BASE_URL": endpoint,
                        "AIHUB_PRODUCT_PROCESSING_API_KEY": "product-key",
                        "AIHUB_PRODUCT_PROCESSING_API_STYLE": style,
                    }
                    with patch("app.product_processing.vision_request_slot"), patch(
                        "app.product_processing.http_json",
                        return_value={"choices": [{"message": {"content": json.dumps(semantic_extraction())}}]},
                    ) as request:
                        result = extract_product([image], config)
                    self.assertEqual(result["model"], "gpt-5.6-terra")
                    request.assert_called_once()
                    for call in request.call_args_list:
                        self.assertEqual(call.args[0], "https://product.invalid/v1/chat/completions")
                        self.assertEqual(call.kwargs["api_key"], "product-key")
                        payload = call.kwargs["payload"]
                        self.assertNotIn("input", payload)
                        content = payload["messages"][0]["content"]
                        self.assertEqual(content[0]["type"], "text")
                        images = [item for item in content if item["type"] == "image_url"]
                        self.assertEqual(len(images), 1)
                        self.assertEqual(images[0]["image_url"]["detail"], "high")
                        self.assertTrue(images[0]["image_url"]["url"].startswith("data:image/jpeg;base64,"))
                        self.assertEqual(payload["response_format"]["type"], "json_schema")
                        self.assertTrue(payload["response_format"]["json_schema"]["strict"])

    def test_independent_service_rejects_incomplete_or_conflicting_config(self):
        shared = {"AIHUB_IMAGE_BASE_URL": "https://images.invalid/v1", "AIHUB_IMAGE_API_KEY": "image-key"}
        for override in (
            {"AIHUB_PRODUCT_PROCESSING_BASE_URL": "https://product.invalid/v1"},
            {"AIHUB_PRODUCT_PROCESSING_API_KEY": "product-key"},
            {"AIHUB_PRODUCT_PROCESSING_API_STYLE": "invalid"},
            {"AIHUB_PRODUCT_PROCESSING_API_STYLE": "responses",
             "AIHUB_PRODUCT_PROCESSING_BASE_URL": "https://product.invalid/v1/chat/completions",
             "AIHUB_PRODUCT_PROCESSING_API_KEY": "product-key"},
        ):
            with self.subTest(keys=list(override)), patch("app.product_processing.http_json") as request:
                with self.assertRaisesRegex(ValueError, "PRODUCT_PROCESSING_CONFIG"):
                    extract_product([], {**shared, **override})
                request.assert_not_called()

    def test_image_failure_retry_keeps_extraction_and_ids(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            image = root / "reference.jpg"
            Image.new("RGB", (1000, 1000), "white").save(image)
            folder = root / "prepared"
            with patch("app.product_processing.extract_product", return_value={"facts": extraction(), "model": "test"}) as extract:
                with patch("app.product_processing.generate_product_main_image", return_value={"ok": False}):
                    with self.assertRaisesRegex(ValueError, "PRODUCT_MAIN_FAILED"):
                        prepare_product([image], folder, {})
                saved = json.loads((folder / "draft.json").read_text(encoding="utf-8"))

                def generate(config, prompt, output, reference, **kwargs):
                    with Image.open(reference) as cropped:
                        self.assertLess(cropped.width, 1000)
                    self.assertIn("3D-print layer lines", prompt)
                    Image.new("RGB", (480, 480), "white").save(output)
                    return {"ok": True, "output": str(output)}

                with patch("app.product_processing.generate_product_main_image", side_effect=generate) as generate_call:
                    result = prepare_product([image], folder, {})
                    again = prepare_product([image], folder, {})
                self.assertEqual(extract.call_count, 1)
                self.assertEqual(generate_call.call_count, 1)
                self.assertEqual(str(result.id), saved["id"])
                self.assertEqual(result.spu.value, saved["spu"]["value"])
                self.assertEqual(result.skus[0].sku.value, saved["skus"][0]["sku"]["value"])
                self.assertEqual(again.assets, result.assets)
                self.assertEqual([a.role.value for a in result.assets], ["main", "detail"])
