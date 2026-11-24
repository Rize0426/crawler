"""Ingestion owns derived copy; generation and retries reuse validated blocks."""

import hashlib
import json
from contextlib import nullcontext
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from uuid import uuid4

from PIL import Image

from app.config import product_processing_connection, validate_service_config
from app.domain.contracts import AssetRole, FieldSource, InputAsset, ProductDraft, SourceField
from app.generation.detail_content import DETAIL_SLOTS, prepare_detail_content_plan
from app.product_preparation import (
    apply_prepared_content, bind_preparation, preparation_current, prepare_import_product,
    refresh_prepared_content,
)


CONFIG = {
    "AIHUB_UNIFIED_PREPARATION": "true",
    "AIHUB_PRODUCT_PROCESSING_BASE_URL": "https://processing.invalid/v1/chat/completions",
    "AIHUB_PRODUCT_PROCESSING_API_KEY": "test-key",
    "AIHUB_PRODUCT_PROCESSING_MODEL": "gpt-5.6-terra",
    "AIHUB_PRODUCT_PROCESSING_API_STYLE": "chat_completions",
    "AIHUB_REFERENCE_REVIEW_PROVIDER": "product_processing",
    "AIHUB_VISION_RETRIES": "0",
}
TEMPLATE = "douyin-miaoshou-v1"


def bundle():
    return {
        "publication": {"title": "收纳摆件", "main_image_title": "收纳摆件", "main_image_subtitle": "桌面收纳"},
        "retrieval": {
            "en": {"title": "Desktop Storage Ornament", "core_phrase": "storage ornament",
                   "search_terms": "desktop storage ornament", "alternate_queries": [], "subtitle_query": "desk storage"},
            "zh-CN": {"title": "收纳摆件", "core_phrase": "收纳摆件", "search_terms": "桌面收纳摆件",
                      "alternate_queries": [], "subtitle_query": "桌面收纳"},
        },
        "detail_plans": {language: {"slots": {slot: [] for slot in DETAIL_SLOTS}} for language in ("en", "zh-CN")},
    }


def response(payload):
    return {"choices": [{"message": {"content": json.dumps(payload, ensure_ascii=False)}}]}


def draft_with_image(root):
    path = root / "source-001.jpg"
    Image.new("RGB", (32, 32), "white").save(path)
    draft = ProductDraft()
    draft.title.value = "收纳摆件"
    draft.form_data["attributes"] = "设计灵感：弧形外壳\n功能：桌面收纳"
    draft.assets = [InputAsset(path=str(path), filename="original-main.jpg", role=AssetRole.MAIN,
        mime_type="image/jpeg", width=32, height=32, sha256=hashlib.sha256(path.read_bytes()).hexdigest())]
    return draft


class UnifiedPreparationTests(TestCase):
    def test_chinese_template_rejects_english_copy_and_reuses_source_and_chinese_queries(self):
        raw = bundle()
        raw["publication"] = {"title": "Storage Ornament", "main_image_title": "Storage Ornament",
                              "main_image_subtitle": "Creative Toy"}
        raw["retrieval"]["zh-CN"]["subtitle_query"] = "桌面收纳"
        draft = ProductDraft()
        draft.form_data["title_zh"] = "中文收纳摆件"
        draft.form_data["product_name"] = "收纳摆件"
        draft.main_image_subtitle.value = "桌面收纳"
        audit = apply_prepared_content(draft, raw, TEMPLATE)
        self.assertEqual(draft.title.value, "中文收纳摆件")
        self.assertEqual(draft.main_image_title.value, "收纳摆件")
        self.assertEqual(draft.main_image_subtitle.value, "桌面收纳")
        self.assertNotIn("publication", audit["errors"])

    def test_crossborder_reuses_same_response_retrieval_title_and_valid_default_material(self):
        raw = bundle()
        raw["publication"] = {"main_image_subtitle": "Creative Toy", "material": ""}
        draft = ProductDraft()
        audit = apply_prepared_content(draft, raw, "miaoshou-crossborder-v1")
        self.assertEqual(draft.title.value, "Desktop Storage Ornament")
        self.assertEqual(draft.main_image_title.value, "Desktop Storage Ornament")
        self.assertEqual(draft.material.value, "PLA")
        self.assertNotIn("publication", audit["errors"])

    def test_explicit_second_language_nested_in_first_is_reused_without_translation(self):
        raw = bundle()
        raw["detail_plans"]["en"]["zh-CN"] = raw["detail_plans"].pop("zh-CN")
        draft = ProductDraft()
        audit = apply_prepared_content(draft, raw, TEMPLATE)
        self.assertEqual(audit["errors"], {})
        self.assertIn("zh-CN", audit["detail_plans"])

    def test_selected_summary_accepts_its_original_evidence_only_before_manual_edit(self):
        from app.product_processing import ProductExtraction, build_draft
        from app.product_preparation import _detail_validation_sources
        from app.generation.detail_content import detail_sources_from_fields
        from tests.test_product_processing import semantic_extraction

        raw = semantic_extraction()
        raw["features"][0]["concise_fact"] = "骨头造型按键"
        draft = build_draft(ProductExtraction.model_validate(raw))
        sources = detail_sources_from_fields(draft.form_data)
        verified = _detail_validation_sources(draft, sources)
        self.assertIn(raw["features"][0]["fact"], verified[DETAIL_SLOTS[0]])
        self.assertIn("按下骨头", verified[DETAIL_SLOTS[1]])
        draft.form_data["attributes"] = "设计灵感：新外壳\n功能：静态摆放"
        edited = detail_sources_from_fields(draft.form_data)
        self.assertEqual(_detail_validation_sources(draft, edited), edited)

    def test_invalid_optional_detail_label_does_not_discard_other_verified_items(self):
        draft = ProductDraft()
        draft.form_data["attributes"] = "设计灵感：弧形外壳\n功能：桌面收纳"
        raw = bundle()
        for language in ("en", "zh-CN"):
            raw["detail_plans"][language]["slots"][DETAIL_SLOTS[0]] = [{
                "label": "弧形外壳" if language == "zh-CN" else "Curved shell",
                "source_label": "弧形外壳", "source_quote": "弧形外壳",
                "kind": "visible_detail", "visible_in_input": True, "visual_evidence": "弧形轮廓清晰可见",
            }, {"label": "Invented unsupported detail"}]
        audit = apply_prepared_content(draft, raw, TEMPLATE)
        self.assertEqual(audit["errors"], {})
        self.assertEqual(len(audit["detail_plans"]["en"]["slots"][DETAIL_SLOTS[0]]), 1)
        self.assertEqual(len(audit["detail_plans"]["en"]["rejected_items"]), 1)

    def test_detail_aliases_keep_exact_source_and_do_not_borrow_later_care_warning(self):
        from app.product_preparation import _prepared_plan_payload
        from app.generation.detail_content import normalize_content_plan

        sources = {DETAIL_SLOTS[0]: "萌趣火箭造型。", DETAIL_SLOTS[1]: "主要用于桌面装饰。应避免高温暴晒。"}
        payload = {"slots": {
            DETAIL_SLOTS[0]: [{"label": "萌趣火箭造型", "source_label": "萌趣火箭造型",
                "source_quote": sources[DETAIL_SLOTS[0]], "kind": "design_inspiration",
                "visible_in_input": True, "visual_evidence": "圆润火箭主体可见"}],
            DETAIL_SLOTS[1]: [{"label": "桌面装饰", "source_label": "主要用于桌面装饰",
                "source_quote": sources[DETAIL_SLOTS[1]], "kind": "function"}],
        }}
        slots, rejected = normalize_content_plan(_prepared_plan_payload(payload, sources, "zh-CN"), sources, "zh-CN")
        self.assertEqual(rejected, [])
        self.assertEqual(slots[DETAIL_SLOTS[1]][0]["source_quote"], "主要用于桌面装饰")
        forbidden = deepcopy(payload)
        forbidden["slots"][DETAIL_SLOTS[1]][0].update(label="高温暴晒", source_label="高温暴晒")
        self.assertTrue(normalize_content_plan(_prepared_plan_payload(forbidden, sources, "zh-CN"), sources, "zh-CN")[1])

    def test_visual_alias_reuses_exact_label_but_rejects_unsupported_quote(self):
        from app.product_preparation import _prepared_plan_payload
        from app.generation.detail_content import normalize_content_plan

        sources = {DETAIL_SLOTS[0]: "主体前方设有深蓝色环形装饰件", DETAIL_SLOTS[1]: ""}
        for kind in ("appearance", "structure", "detail"):
            payload = {"slots": {DETAIL_SLOTS[1]: [], DETAIL_SLOTS[0]: [{
                "label": "深蓝环形件", "source_label": "深蓝色环形装饰件",
                "source_quote": "深蓝色环形装饰件", "kind": kind,
                "visible_in_input": True, "visual_evidence": "前方可见深蓝色圆环",
            }]}}
            slots, rejected = normalize_content_plan(_prepared_plan_payload(payload, sources, "zh-CN"), sources, "zh-CN")
            self.assertEqual(rejected, [])
            self.assertEqual(slots[DETAIL_SLOTS[0]][0]["label"], "深蓝色环形装饰件")
            payload["slots"][DETAIL_SLOTS[0]][0]["source_quote"] = "不可见的内部结构"
            self.assertTrue(normalize_content_plan(_prepared_plan_payload(payload, sources, "zh-CN"), sources, "zh-CN")[1])
            payload["slots"][DETAIL_SLOTS[0]][0].update(
                source_quote="深蓝色环形装饰件", visible_in_input=False,
            )
            self.assertTrue(normalize_content_plan(_prepared_plan_payload(payload, sources, "zh-CN"), sources, "zh-CN")[1])

    def test_packaging_sentence_is_not_a_product_dimensions_violation(self):
        from app.generation.text import generation_contract_violations

        self.assertEqual(generation_contract_violations({
            "bullet_points": ["Includes protective bubble packaging.", "Finished size: 100 x 100 x 150 mm."],
        }), [])
        self.assertTrue(generation_contract_violations({"description": "Package dimensions: 100 x 100 x 150 mm."}))

    def test_one_color_does_not_require_an_artificial_combination_claim(self):
        from app.generation.text import generation_contract_violations

        self.assertEqual(generation_contract_violations(
            {"title": "Purple Desktop Rocket Model", "description": "Purple rocket desktop display."},
            {"sku_count": 1, "component_colors": ["Purple"]}), [])
        self.assertTrue(generation_contract_violations(
            {"description": "Choose a color."}, {"sku_count": 1, "component_colors": ["Purple"]}))

    def test_image_only_import_shares_semantic_extraction_without_extra_preparation_call(self):
        from tests.test_product_processing import semantic_extraction

        with TemporaryDirectory() as directory:
            root = Path(directory)
            raw = semantic_extraction()
            raw["preparation"] = bundle()
            draft = ProductDraft()
            draft.assets = draft_with_image(root).assets
            fresh = ProductDraft(assets=draft.assets)
            with patch("app.product_processing.extract_product", return_value={
                "facts": raw, "model": "gpt-5.6-terra",
            }) as extraction, patch("app.product_preparation.http_json") as extra:
                first, _, audit = prepare_import_product(draft, "", CONFIG,
                    template_key=TEMPLATE, destination=root / "prepared")
                second, _, retry = prepare_import_product(fresh, "", CONFIG,
                    template_key=TEMPLATE, destination=root / "prepared")
            extraction.assert_called_once()
            extra.assert_not_called()
            self.assertEqual(first.skus[0].spec_1.value, "奶油白")
            self.assertEqual(first.product_length.value, 75)
            self.assertEqual(first.assets[0].role, AssetRole.DETAIL)
            self.assertEqual(first.assets[1].role, AssetRole.DETAIL)
            self.assertEqual(first.assets[0].filename, "subject-main.jpg")
            self.assertTrue(audit["called"])
            self.assertTrue(retry["reused"])
            self.assertEqual(first.title.value, second.title.value)

    def test_connections_support_both_protocols_and_reject_partial_credentials(self):
        self.assertEqual(product_processing_connection(CONFIG)[0], CONFIG["AIHUB_PRODUCT_PROCESSING_BASE_URL"])
        alternate = {**CONFIG, "AIHUB_PRODUCT_PROCESSING_BASE_URL": "https://processing.invalid/v1",
                     "AIHUB_PRODUCT_PROCESSING_API_STYLE": "responses"}
        self.assertEqual(product_processing_connection(alternate)[0], "https://processing.invalid/v1/responses")
        with self.assertRaises(ValueError):
            product_processing_connection({**CONFIG, "AIHUB_PRODUCT_PROCESSING_API_KEY": ""})
        self.assertEqual(validate_service_config(CONFIG, require_text=False, require_image=False,
                                               require_oss=False, require_vision=True), [])

    def test_one_import_request_cache_survives_fresh_parser_uuids(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            payload = {"source_fields": {}, "analysis": {"main_image": 1, "same_subject": True, "images": [{
                "file": 1, "role": "main", "confidence": .99, "white_background": True,
                "has_visible_text": False, "single_product_subject": True}]}, "preparation": bundle()}
            first = draft_with_image(root)
            second = draft_with_image(root)
            second.version = 9
            second.skus[0].price.value = 123
            with patch("app.product_preparation.product_image_generation_lock", return_value=nullcontext()), patch(
                "app.product_preparation.vision_request_slot", return_value=nullcontext(),
            ), patch("app.product_preparation.http_json", return_value=response(payload)) as request:
                prepared, analysis, audit = prepare_import_product(first, "原文", CONFIG,
                    template_key=TEMPLATE, destination=root / "prepared")
                _, _, retried = prepare_import_product(second, "原文", CONFIG,
                    template_key=TEMPLATE, destination=root / "prepared")
            request.assert_called_once()
            self.assertEqual(request.call_args.kwargs["payload"]["model"], "gpt-5.6-terra")
            self.assertIn("original-main.jpg", request.call_args.kwargs["payload"]["messages"][0]["content"][0]["text"])
            self.assertTrue(audit["called"])
            self.assertTrue(retried["reused"])
            self.assertEqual(analysis["main_image"], str(Path(prepared.assets[0].path).resolve()))
            self.assertTrue(preparation_current(prepared, TEMPLATE))
            self.assertTrue(preparation_current(second, TEMPLATE))

    def test_facts_require_source_evidence_and_manual_values_are_preserved(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            draft = ProductDraft(weight=SourceField(value=.7, source=FieldSource.MANUAL))
            draft.product_width = SourceField(source=FieldSource.MANUAL)
            payload = {"source_fields": {"weight": .2, "product_length": 20, "product_width": 40,
                       "product_height": 99, "spu": "INVENTED", "brand_id": 42},
                       "fact_evidence": {"product_length": {"quote": "20 mm", "image_index": None},
                                         "product_width": {"quote": "20 mm", "image_index": None}},
                       "preparation": bundle()}
            with patch("app.product_preparation.product_image_generation_lock", return_value=nullcontext()), patch(
                "app.product_preparation.vision_request_slot", return_value=nullcontext(),
            ), patch("app.product_preparation.http_json", return_value=response(payload)):
                prepared, _, _ = prepare_import_product(draft, "Length: 20 mm", CONFIG,
                    template_key=TEMPLATE, destination=root)
            self.assertEqual(prepared.weight.value, .7)
            self.assertEqual(prepared.product_length.value, 20)
            self.assertIsNone(prepared.product_width.value)
            self.assertIsNone(prepared.product_height.value)
            self.assertIsNone(prepared.spu.value)
            self.assertIsNone(prepared.brand_id.value)

    def test_missing_blocks_are_pending_and_valid_blocks_are_retained(self):
        raw = bundle()
        del raw["retrieval"]["en"]
        raw["detail_plans"]["en"] = {"slots": {DETAIL_SLOTS[0]: [{"label": "fake"}], DETAIL_SLOTS[1]: []}}
        draft = ProductDraft()
        audit = apply_prepared_content(draft, raw, TEMPLATE)
        self.assertEqual(audit["status"], "needs_review")
        self.assertIn("retrieval.en", audit["errors"])
        self.assertIn("detail_plans.en", audit["errors"])
        self.assertIn("zh-CN", audit["retrieval"])
        self.assertIn("zh-CN", audit["detail_plans"])
        self.assertTrue(preparation_current(draft, TEMPLATE))

    def test_manual_and_confirmed_copy_cannot_be_replaced(self):
        draft = ProductDraft(title=SourceField(value="人工标题", source=FieldSource.MANUAL))
        draft.main_image_title = SourceField(value="已确认短标题", confirmed=True)
        apply_prepared_content(draft, bundle(), TEMPLATE)
        self.assertEqual(draft.title.value, "人工标题")
        self.assertEqual(draft.main_image_title.value, "已确认短标题")

    def test_prices_ids_status_and_provenance_do_not_invalidate_preparation(self):
        with TemporaryDirectory() as directory:
            draft = draft_with_image(Path(directory))
            apply_prepared_content(draft, bundle(), TEMPLATE)
            draft.version += 1
            draft.spu.value = "NEW-ID"
            draft.skus[0].stock.value = 3
            draft.skus[0].price.value = 999
            draft.title.confirmed = True
            draft.assets[0].id = uuid4()
            generated = draft.assets[0].model_copy(deep=True)
            generated.id = uuid4()
            generated.origin = "generated"
            generated.slot = "02_detail_closeup"
            draft.assets.append(generated)
            self.assertTrue(preparation_current(draft, TEMPLATE))
            with patch("app.product_preparation.http_json") as request:
                audit = refresh_prepared_content(draft, CONFIG, template_key=TEMPLATE)
            request.assert_not_called()
            self.assertTrue(audit["reused"])
            draft.form_data["attributes"] = "新事实"
            self.assertFalse(preparation_current(draft, TEMPLATE))

    def test_repair_only_failed_language_keeps_successful_results(self):
        raw = bundle()
        del raw["retrieval"]["en"]
        draft = ProductDraft()
        apply_prepared_content(draft, raw, TEMPLATE)
        previous = deepcopy(draft.form_data["_preparation"]["detail_plans"])
        with patch("app.product_preparation.vision_request_slot", return_value=nullcontext()), patch(
            "app.product_preparation.http_json", return_value=response({"preparation": {
                "retrieval": {"en": bundle()["retrieval"]["en"]},
                "publication": {"title": "SHOULD NOT OVERWRITE"},
            }}),
        ) as request:
            audit = refresh_prepared_content(draft, CONFIG, template_key=TEMPLATE, force=True)
        self.assertEqual(audit["repaired_blocks"], ["retrieval.en"])
        self.assertEqual(draft.title.value, "收纳摆件")
        self.assertEqual(draft.form_data["_preparation"]["detail_plans"], previous)
        self.assertEqual(audit["status"], "ready")
        request.assert_called_once()
        content = request.call_args.kwargs["payload"]["messages"][0]["content"]
        self.assertEqual(len(content), 1)

    def test_title_edit_refreshes_copy_queries_but_reuses_detail_plans(self):
        draft = ProductDraft()
        apply_prepared_content(draft, bundle(), TEMPLATE)
        draft.title.value = "新标题"
        with patch("app.product_preparation.vision_request_slot", return_value=nullcontext()), patch(
            "app.product_preparation.http_json", return_value=response({"preparation": bundle()}),
        ):
            audit = refresh_prepared_content(draft, CONFIG, template_key=TEMPLATE)
        self.assertEqual(set(audit["repaired_blocks"]), {"publication", "retrieval.en", "retrieval.zh-CN"})

    def test_downstream_retrieval_and_planning_do_not_call_model(self):
        from app.pipeline.context import context_from_product
        from app.pipeline.retrieval_seed import RetrievalSeedError, resolve_retrieval_seed
        from app.product_sources import source_route_for_language

        with TemporaryDirectory() as directory:
            root = Path(directory)
            draft = draft_with_image(root)
            apply_prepared_content(draft, bundle(), TEMPLATE)
            context = context_from_product(draft, root / "run", template_key=TEMPLATE, image_text_language="zh-CN")
            frozen = json.loads(context.product_facts_path.read_text(encoding="utf-8"))
            with patch("app.pipeline.retrieval_seed.http_json") as retrieval, patch(
                "app.generation.detail_content.http_json",
            ) as planning:
                resolved = resolve_retrieval_seed(context, source_route_for_language("en"), CONFIG)
                plan = prepare_detail_content_plan(sources=frozen["detail_facts"], input_images=[],
                    language="en", config=CONFIG, destination=root, prepared_bundle=frozen["preparation"])
                changed = ProductDraft.model_validate_json(context.product_draft_path.read_text(encoding="utf-8"))
                changed.title.value = "changed"
                context.product_draft_path.write_text(changed.model_dump_json(), encoding="utf-8")
                with self.assertRaises(RetrievalSeedError):
                    resolve_retrieval_seed(context, source_route_for_language("en"), CONFIG)
            retrieval.assert_not_called()
            planning.assert_not_called()
            self.assertEqual(resolved["core_phrase"], "storage ornament")
            self.assertEqual(plan["provider"], "product_processing")

    def test_changed_image_contents_invalidate_even_with_old_asset_metadata(self):
        with TemporaryDirectory() as directory:
            draft = draft_with_image(Path(directory))
            apply_prepared_content(draft, bundle(), TEMPLATE)
            Path(draft.assets[0].path).write_bytes(b"replacement")
            self.assertFalse(preparation_current(draft, TEMPLATE))

    def test_crossborder_translation_retains_original_detail_evidence(self):
        from app.pipeline.context import context_from_product

        with TemporaryDirectory() as directory:
            root = Path(directory)
            draft = draft_with_image(root)
            original = deepcopy(draft.form_data["attributes"])
            raw = bundle()
            raw["publication"] = {"title": "Desktop Storage Ornament", "main_image_subtitle": "Desk Storage",
                                  "material": "PLA", "attributes": "Design Inspiration: Curved shell\nFunction: Desk storage"}
            audit = apply_prepared_content(draft, raw, "miaoshou-crossborder-v1")
            self.assertNotIn("publication", audit["errors"])
            self.assertNotEqual(draft.form_data["attributes"], original)
            context = context_from_product(draft, root / "run", template_key="miaoshou-crossborder-v1")
            facts = json.loads(context.product_facts_path.read_text(encoding="utf-8"))
            self.assertEqual(facts["detail_facts"], audit["source_details"])
            self.assertIn("弧形外壳", facts["detail_facts"][DETAIL_SLOTS[0]])

    def test_missing_repair_block_cannot_turn_failure_into_success(self):
        raw = bundle()
        del raw["publication"]
        draft = ProductDraft()
        apply_prepared_content(draft, raw, TEMPLATE)
        with patch("app.product_preparation.vision_request_slot", return_value=nullcontext()), patch(
            "app.product_preparation.http_json", return_value=response({"preparation": {}}),
        ):
            audit = refresh_prepared_content(draft, CONFIG, template_key=TEMPLATE, force=True)
        self.assertEqual(audit["status"], "needs_review")
        self.assertIn("publication", audit["errors"])
        self.assertFalse(draft.form_data["_publication_copy_audit"]["ok"])

    def test_measurements_reject_numeric_guesses_and_convert_printed_units(self):
        from app.product_preparation import measurement_supported

        for value, quote, field, supported in (
            (.25, "250 grams", "weight", True), (200, "20 cm", "product_length", True),
            (40, "20x30x40 mm", "product_height", True),
            (.3, "2026-11", "weight", False), (99, "20 mm", "product_height", False),
            (True, "1 mm", "product_width", False),
        ):
            with self.subTest(quote=quote, field=field):
                self.assertEqual(measurement_supported(value, quote, field), supported)


class UnifiedImportIntegrationTests(TestCase):
    def test_copy_stage_does_not_overwrite_approved_manual_copy(self):
        from types import SimpleNamespace
        from unittest.mock import Mock
        from app.worker.actors import _apply_stage_data

        draft = ProductDraft(title=SourceField(value="人工标题", source=FieldSource.MANUAL))
        apply_prepared_content(draft, bundle(), TEMPLATE)
        record = SimpleNamespace(draft=draft.model_dump(mode="json"))
        snapshot = deepcopy(record.draft)
        db = Mock()
        _apply_stage_data(db, record, "generate_copy", {"listing": {"title": "WRONG"}})
        self.assertEqual(record.draft, snapshot)
        db.flush.assert_not_called()

    def test_worker_uses_one_preparation_and_skips_old_enrichment_and_translation(self):
        from datetime import datetime, timezone
        from types import SimpleNamespace
        from unittest.mock import Mock
        from app.worker import actors

        with TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "upload"
            source.mkdir()
            draft = draft_with_image(source)
            (source / "listing.txt").write_text("商品标题：收纳摆件", encoding="utf-8")
            record = SimpleNamespace(id=uuid4(), batch_id=uuid4(), status="pending", storage_path=str(source),
                original_name="product", created_at=datetime.now(timezone.utc), summary={})
            database = Mock()
            database.__enter__ = Mock(return_value=database)
            database.__exit__ = Mock(return_value=None)
            database.bind = None
            database.get.side_effect = [record, SimpleNamespace(template_key=TEMPLATE)]
            database.scalar.return_value = record
            database.scalars.return_value.all.return_value = []
            with patch.object(actors, "SessionLocal", return_value=database), patch.object(
                actors, "load_dotenv", return_value=CONFIG,
            ), patch.object(actors, "import_loose_files", return_value=draft), patch.object(
                actors, "import_content_sha256", return_value="a" * 64,
            ), patch.object(actors, "_save_product", return_value=SimpleNamespace(id=draft.id)) as save, patch.object(
                actors, "complete_missing_fields",
            ) as complete, patch.object(actors, "analyze_product_images") as legacy_vision, patch(
                "app.product_preparation.product_image_generation_lock", return_value=nullcontext(),
            ), patch("app.product_preparation.vision_request_slot", return_value=nullcontext()), patch(
                "app.product_preparation.http_json", return_value=response({"source_fields": {}, "preparation": bundle()}),
            ) as request, patch("app.importers.translation.http_json") as translation:
                actors.parse_import.fn(str(record.id))
            self.assertEqual(record.status, "completed", getattr(record, "error_message", None))
            request.assert_called_once()
            complete.assert_not_called()
            legacy_vision.assert_not_called()
            translation.assert_not_called()
            saved = save.call_args.args[2]
            self.assertTrue(preparation_current(saved, TEMPLATE))

    def test_prepared_listing_never_calls_legacy_optimizer_even_if_copy_invalid(self):
        from app.pipeline.context import context_from_product
        from app.pipeline.stages import generate_copy

        with TemporaryDirectory() as directory:
            root = Path(directory)
            draft = draft_with_image(root)
            apply_prepared_content(draft, bundle(), TEMPLATE)
            context = context_from_product(draft, root / "run", template_key=TEMPLATE, image_text_language="zh-CN")
            (context.output_dir / "top10.json").write_text("[]", encoding="utf-8")
            with patch("app.generation.text.optimize_listing") as optimizer:
                generate_copy(context)
            optimizer.assert_not_called()

    def test_saving_copy_price_or_category_never_calls_a_model(self):
        from app.api import product_routes
        from app.api.schemas import ProductPatch
        from app.http_client import HttpRequestError
        from tests.test_web_contracts import BatchFormRunTests

        batch, record, draft, db = BatchFormRunTests().make_state()
        batch.template_key = TEMPLATE
        apply_prepared_content(draft, bundle(), TEMPLATE)
        record.draft = draft.model_dump(mode="json")
        draft.title.value = "Edited title"
        with patch("app.product_preparation.refresh_prepared_content", side_effect=HttpRequestError("unavailable")) as repair, patch.object(
            product_routes, "sync_product_children",
        ), patch("app.config.load_dotenv", return_value=CONFIG):
            first = product_routes.patch_product(record.id, ProductPatch(version=1, draft=draft), db, "test-user")
            self.assertEqual(first.title.value, "Edited title")
            self.assertTrue(first.form_data["_preparation"]["refresh_pending"])
            first.skus[0].price.value = 50
            second = product_routes.patch_product(record.id, ProductPatch(version=2, draft=first), db, "test-user")
            second.category_id.value = "123456"
            product_routes.patch_product(record.id, ProductPatch(version=3, draft=second), db, "test-user")
        repair.assert_not_called()

    def test_blank_crossborder_title_accepts_translated_name(self):
        draft = ProductDraft()
        draft.main_image_title.value = "星愿星尘魔法棒"
        draft.main_image_subtitle.value = "创意玩具"
        raw = bundle()
        raw["publication"] = {
            "title": "Star Dust Magic Wand", "main_image_title": "Star Dust Wand",
            "main_image_subtitle": "Role Play Prop", "material": "PLA",
        }
        audit = apply_prepared_content(draft, raw, "miaoshou-crossborder-v1")
        self.assertEqual(draft.title.value, "Star Dust Magic Wand")
        self.assertNotIn("publication", audit["errors"])

    def test_chinese_main_copy_is_still_pending_for_english_template(self):
        draft = ProductDraft()
        draft.main_image_title.value = "星愿魔法棒"
        raw = bundle()
        raw["publication"] = {"title": "Star Dust Magic Wand", "main_image_title": "星愿魔法棒"}
        audit = apply_prepared_content(draft, raw, "miaoshou-crossborder-v1")
        self.assertIn("publication", audit["errors"])

    def test_single_color_is_distinct_from_component_palette_in_both_english_templates(self):
        for template in ("amazon-us-v1", "miaoshou-crossborder-v1"):
            with self.subTest(template=template):
                draft = ProductDraft(component_colors=["焦糖棕", "奶油白"])
                draft.skus[0].sku_spec_name.value = "颜色"
                draft.skus[0].spec_1.value = "焦糖棕、奶油白"
                raw = bundle()
                raw["publication"] = {
                    "title": "Caramel Brown Beaver Desk Ornament", "main_image_title": "Beaver Ornament",
                    "main_image_subtitle": "Desk Ornament", "color_0": "Caramel Brown", "color_1": "Cream White",
                    "sku_0_sku_spec_name": "Color", "sku_0_spec_1": "Caramel Brown, Cream White",
                    "description": "One fixed color combination of Caramel Brown and Cream White.",
                }
                apply_prepared_content(draft, raw, template)
                prefix = "color:" if template == "amazon-us-v1" else ""
                self.assertEqual(draft.skus[0].spec_1.value, prefix + "Caramel Brown")
                self.assertEqual(draft.component_colors, ["Caramel Brown", "Cream White"])

    def test_multi_sku_and_manual_color_values_are_not_replaced_by_first_component(self):
        from app.domain.contracts import SkuDraft

        for manual, multi in ((True, False), (False, True)):
            with self.subTest(manual=manual, multi=multi):
                draft = ProductDraft(component_colors=["Red", "Blue"])
                draft.skus[0].sku_spec_name.value = "Color"
                draft.skus[0].spec_1 = SourceField(value="color:Blue",
                    source=FieldSource.MANUAL if manual else FieldSource.TXT)
                if multi:
                    draft.skus.append(SkuDraft())
                    draft.skus[1].sku_spec_name.value = "Color"
                    draft.skus[1].spec_1.value = "color:Red"
                raw = bundle()
                raw["publication"].update(
                    title="Colorful Desktop Storage Ornament", color_0="Red", color_1="Blue",
                    sku_0_spec_1="color:Red" if manual else "color:Blue", sku_1_spec_1="color:Red",
                )
                apply_prepared_content(draft, raw, "amazon-us-v1")
                self.assertEqual(draft.skus[0].spec_1.value, "color:Blue")
                if multi:
                    self.assertEqual(draft.skus[1].spec_1.value, "color:Red")

    def test_file_import_translates_all_populated_amazon_specs_in_one_request(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            draft = draft_with_image(root)
            draft.skus[0].sku.value = "SKU-ORIGINAL"
            draft.skus[0].sku_spec_name.value = "颜色"
            draft.skus[0].spec_1.value = "color:紫色"
            draft.skus[0].spec_2.value = "size:小号"
            raw = bundle()
            raw["publication"].update(
                title="Purple Desktop Storage Ornament With Curved Shell",
                sku_0_sku_spec_name="Color", sku_0_spec_1="color:Purple", sku_0_spec_2="size:Small",
            )
            with patch("app.product_preparation.product_image_generation_lock", return_value=nullcontext()), patch(
                "app.product_preparation.vision_request_slot", return_value=nullcontext(),
            ), patch("app.product_preparation.http_json", return_value=response({"preparation": raw})) as request:
                prepare_import_product(draft, "颜色：紫色，小号", CONFIG,
                    template_key="amazon-us-v1", destination=root / "prepared")
            request.assert_called_once()
            self.assertEqual(draft.skus[0].spec_1.value, "color:Purple")
            self.assertEqual(draft.skus[0].spec_2.value, "size:Small")
            self.assertEqual(draft.skus[0].sku.value, "SKU-ORIGINAL")

    def test_client_cannot_forge_preparation_status_or_drop_processing_evidence(self):
        from app.api import product_routes
        from app.api.schemas import ProductPatch
        from tests.test_web_contracts import BatchFormRunTests

        batch, record, draft, db = BatchFormRunTests().make_state()
        batch.template_key = TEMPLATE
        raw = bundle()
        del raw["retrieval"]["en"]
        apply_prepared_content(draft, raw, TEMPLATE)
        draft.form_data["_processing_extraction"] = {"evidence": "server"}
        record.draft = draft.model_dump(mode="json")
        draft.form_data["_preparation"]["errors"] = {}
        draft.form_data["_preparation"]["status"] = "ready"
        draft.form_data.pop("_processing_extraction")
        with patch("app.product_preparation.refresh_prepared_content") as repair, patch.object(
            product_routes, "sync_product_children",
        ):
            result = product_routes.patch_product(record.id, ProductPatch(version=1, draft=draft), db, "test-user")
        self.assertIn("retrieval.en", result.form_data["_preparation"]["errors"])
        self.assertEqual(result.form_data["_processing_extraction"], {"evidence": "server"})
        repair.assert_not_called()


class UnifiedSemanticEntryTests(TestCase):
    def test_single_image_uses_processing_connection_and_prepares_details_once(self):
        from app.importers.vision import describe_single_product_image

        for style in ("chat_completions", "responses"):
            with self.subTest(style=style), TemporaryDirectory() as directory:
                path = Path(directory) / "input.jpg"
                Image.new("RGB", (16, 16), "white").save(path)
                raw = {"product_title_en": "Storage ornament", "search_keyword_en": "storage ornament",
                       "product_description_en": "Desktop storage ornament", "preparation": bundle()}
                config = {**CONFIG, "AIHUB_PRODUCT_PROCESSING_BASE_URL": "https://processing.invalid/v1",
                          "AIHUB_PRODUCT_PROCESSING_API_STYLE": style}
                with patch("app.importers.vision.http_json", return_value=response(raw)) as request, patch(
                    "app.importers.vision.vision_request_slot", return_value=nullcontext(),
                ), patch("app.generation.detail_content.http_json") as detail:
                    result = describe_single_product_image(path, config, product_info="人工事实")
                    prepare_detail_content_plan(sources=result["_detail_sources"], input_images=[path],
                        language="en", config=config, destination=path.parent,
                        prepared_bundle=result["_preparation"])
                request.assert_called_once()
                detail.assert_not_called()
                self.assertEqual(result["provider"], "product_processing")
                self.assertEqual(result["product_info"], "人工事实")
                self.assertEqual(request.call_args.kwargs["payload"]["model"], "gpt-5.6-terra")

    def test_external_candidates_and_gallery_use_processing_api_with_no_image_config(self):
        from app.vision.candidate_semantics import review_candidate_thumbnails
        from app.vision.reference_service import reference_supplement_reviewer

        with TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "input.jpg"
            Image.new("RGB", (24, 24), "white").save(path)
            raw = {"candidates": [{"candidate_index": 1, "category_match": .9, "structure_match": .8,
                    "appearance_match": .8, "same_product_type": True, "reference_usable": True,
                    "hard_conflict": False, "reason": "same structure"}]}
            with patch("app.vision.candidate_semantics.http_json", return_value=response(raw)) as request, patch(
                "app.vision.candidate_semantics.vision_request_slot", return_value=nullcontext(),
            ):
                first = review_candidate_thumbnails(input_images=[path], candidates=[{
                    "candidate_index": 1, "thumbnail_file": str(path)}], description={}, config=CONFIG,
                    destination=root / "candidate")
                reviewer = reference_supplement_reviewer({}, [path], CONFIG, root / "gallery")
                second = reviewer([path])
            self.assertEqual(request.call_count, 2)
            self.assertEqual(first["provider"], "product_processing")
            self.assertEqual(second["model"], "gpt-5.6-terra")
            self.assertTrue(all(call.args[0] == CONFIG["AIHUB_PRODUCT_PROCESSING_BASE_URL"]
                                for call in request.call_args_list))

    def test_disabled_references_skip_collection_download_and_semantic_review(self):
        from app.single_image_generation.workflow import collect_top_product
        from app.vision.reference_download import download_reference_candidates
        from app.vision.reference_service import ensure_generation_references

        with TemporaryDirectory() as directory:
            root = Path(directory)
            config = {**CONFIG, "AIHUB_EXTERNAL_REFERENCES_ENABLED": "false"}
            with patch("app.single_image_generation.workflow.fetch_es_candidates") as collection, patch(
                "app.vision.reference_service.review_candidate_thumbnails",
            ) as semantic, patch("app.vision.reference_download.download_single_reference_candidate") as download:
                top, source, _ = collect_top_product({}, root / "missing.jpg", root, es_url="", config=config)
                self.assertEqual(download_reference_candidates(top, root), [])
                self.assertEqual(ensure_generation_references(explicit_paths=[], candidate_file=root / "missing.json",
                    destination=root, config=config), [])
            self.assertEqual(source, "input_main_only")
            collection.assert_not_called()
            semantic.assert_not_called()
            download.assert_not_called()
