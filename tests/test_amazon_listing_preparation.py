"""Amazon details consume current Listing copy, with no attribute or paid API workflow."""

import json
from contextlib import nullcontext
from threading import Event
from unittest.mock import patch

import pytest

from app.domain.contracts import FieldSource, ProductDraft, SourceField
from app.generation.detail_content import (
    AMAZON_ATTRIBUTE_FIELDS, AMAZON_DETAIL_SOURCE_VERSION, DETAIL_SLOTS,
    amazon_listing_source_fields, detail_sources_for_product, normalize_content_plan, prepare_detail_content_plan,
)
from app.pipeline.context import context_from_product
from app.product_preparation import (
    apply_prepared_content, bind_preparation, preparation_block_current, preparation_current,
    preparation_instructions, prepare_import_product, prepared_detail_plan, refresh_prepared_content,
)
from app.product_processing import _validated_extraction, build_draft, extract_product, extraction_prompt_schema
from tests.test_product_processing import semantic_extraction
from tests.test_unified_preparation import CONFIG, bundle, draft_with_image, response


TEMPLATE = "amazon-us-v1"


def amazon_bundle():
    raw = bundle()
    raw["publication"] = {
        "title": "Bunny Desktop Organizer With Removable Drawer",
        "main_image_title": "Bunny Organizer", "main_image_subtitle": "Desktop Storage",
        "bullet_points": ["Drawer storage for stationery.", "Rounded shell with bunny ears."],
        "description": "A removable drawer holds small desk items.",
        "search_terms": "bunny desktop organizer drawer",
        "sku_0_sku_spec_name": "Color", "sku_0_spec_1": "color:White",
    }
    for language in ("en", "zh-CN"):
        raw["detail_plans"][language]["slots"] = {
            DETAIL_SLOTS[0]: [{
                "label": "Rounded shell" if language == "en" else "圆润外壳",
                "source_label": "Rounded shell", "source_quote": "Rounded shell with bunny ears.",
                "source_field": "listing.bullet_points.1", "kind": "visible_detail",
                "visible_in_input": True, "visual_evidence": "Rounded shell is visible on the original subject.",
            }],
            DETAIL_SLOTS[1]: [{
                "label": "Drawer storage" if language == "en" else "抽屉收纳",
                "source_label": "Drawer storage", "source_quote": "Drawer storage for stationery.",
                "source_field": "listing.bullet_points.0", "kind": "storage",
            }, {
                "label": "removable drawer" if language == "en" else "可取出抽屉",
                "source_label": "removable drawer", "source_quote": "A removable drawer holds small desk items.",
                "source_field": "listing.description", "kind": "operation",
            }],
        }
    return raw


def prepared():
    draft = ProductDraft()
    audit = apply_prepared_content(draft, amazon_bundle(), TEMPLATE)
    assert audit["errors"] == {}
    return draft, audit


def test_plans_use_final_listing_fields_and_chinese_translations_survive_downstream():
    draft, audit = prepared()
    assert audit["detail_source_version"] == AMAZON_DETAIL_SOURCE_VERSION
    assert preparation_current(draft, TEMPLATE)
    for language in ("en", "zh-CN"):
        saved = prepared_detail_plan(audit, audit["source_details"], language)
        assert saved["mode"] == "verified_source_excerpts"
        for slot, items in saved["slots"].items():
            assert items
            for item in items:
                field = amazon_listing_source_fields(draft)[item["source_field"]]
                assert field[item["source_start"]:item["source_end"]] == item["source_quote"]
        # Source-field object ordering may change in JSON/JSONB storage.
        audit["detail_plans"][language]["source_fields"] = dict(
            reversed(list(audit["detail_plans"][language]["source_fields"].items())))
        assert prepared_detail_plan(audit, audit["source_details"], language)["slots"] == saved["slots"]
    assert audit["detail_plans"]["zh-CN"]["slots"][DETAIL_SLOTS[0]][0]["label"] == "圆润外壳"


@pytest.mark.parametrize("change", ["wrong_field", "hidden_field", "cross_field", "unsupported", "invisible", "wrong_language"])
def test_listing_evidence_and_visibility_are_checked(change):
    draft, _ = prepared()
    payload = amazon_bundle()["detail_plans"]["en"]
    item = payload["slots"][DETAIL_SLOTS[0]][0]
    if change == "wrong_field":
        item["source_field"] = "listing.bullet_points.0"
    elif change == "hidden_field":
        item["source_field"] = "attributes"
    elif change == "cross_field":
        item["source_quote"] += "\nA removable drawer holds small desk items."
    elif change == "unsupported":
        item.update(source_label="Waterproof", label="Waterproof", source_quote="Waterproof")
    elif change == "invisible":
        item["visible_in_input"] = False
    else:
        item["label"] = "圆润外壳"
    slots, rejected = normalize_content_plan(payload, detail_sources_for_product(draft, TEMPLATE), "en",
                                             source_fields=amazon_listing_source_fields(draft))
    assert rejected
    assert not slots[DETAIL_SLOTS[0]]
    assert slots[DETAIL_SLOTS[1]]


def test_omitted_source_field_is_only_inferred_for_unique_exact_match():
    draft, _ = prepared()
    payload = amazon_bundle()["detail_plans"]["en"]
    payload["slots"][DETAIL_SLOTS[0]][0].pop("source_field")
    sources = detail_sources_for_product(draft, TEMPLATE)
    fields = amazon_listing_source_fields(draft)
    slots, rejected = normalize_content_plan(payload, sources, "en", source_fields=fields)
    assert not rejected
    assert slots[DETAIL_SLOTS[0]][0]["source_field"] == "listing.bullet_points.1"
    draft.listing.bullet_points[3].value = draft.listing.bullet_points[1].value
    slots, rejected = normalize_content_plan(
        payload, detail_sources_for_product(draft, TEMPLATE), "en", source_fields=amazon_listing_source_fields(draft))
    assert rejected and not slots[DETAIL_SLOTS[0]]


def test_restrictions_are_not_removed_from_listing_claims():
    draft, _ = prepared()
    draft.listing.bullet_points[0].value = "Do not use Drawer storage for liquids."
    payload = amazon_bundle()["detail_plans"]["en"]
    payload["slots"][DETAIL_SLOTS[1]] = [{
        "source_field": "listing.bullet_points.0", "source_quote": "Drawer storage",
        "source_label": "Drawer storage", "label": "Drawer storage", "kind": "storage",
    }]
    slots, rejected = normalize_content_plan(
        payload, detail_sources_for_product(draft, TEMPLATE), "en", source_fields=amazon_listing_source_fields(draft))
    assert rejected and not slots[DETAIL_SLOTS[1]]


def test_final_manual_copy_is_authoritative_even_when_model_returns_different_copy():
    draft = ProductDraft()
    draft.listing.bullet_points[1] = SourceField(value="Manual bunny ears.", source=FieldSource.MANUAL)
    draft.listing.description = SourceField(value="", confirmed=True)
    draft.form_data.update(attributes="Hidden obsolete details", function="Invented hidden function")
    audit = apply_prepared_content(draft, amazon_bundle(), TEMPLATE,
                                   source_details=dict.fromkeys(DETAIL_SLOTS, "Hidden obsolete details"))
    assert draft.listing.bullet_points[1].value == "Manual bunny ears."
    assert draft.listing.description.value == ""
    assert set(AMAZON_ATTRIBUTE_FIELDS).isdisjoint(draft.form_data)
    assert "Hidden" not in str(audit)
    assert "Manual bunny ears." in audit["source_details"][DETAIL_SLOTS[0]]
    assert not audit["detail_plans"]["en"]["slots"][DETAIL_SLOTS[0]]
    assert len(audit["detail_plans"]["en"]["slots"][DETAIL_SLOTS[1]]) == 1
    prompt = preparation_instructions(TEMPLATE, draft)
    assert "Manual bunny ears." in prompt
    assert '"listing.description": ""' in prompt


@pytest.mark.parametrize("field", ["bullet", "description"])
def test_listing_edit_invalidates_both_detail_languages_but_not_retrieval(field):
    draft, _ = prepared()
    target = draft.listing.bullet_points[0] if field == "bullet" else draft.listing.description
    target.value = "Edited supported storage."
    assert not preparation_current(draft, TEMPLATE)
    for language in ("en", "zh-CN"):
        assert not preparation_block_current(draft, f"detail_plans.{language}", TEMPLATE)
        assert preparation_block_current(draft, f"retrieval.{language}", TEMPLATE)


def test_prices_stock_category_and_legacy_attributes_do_not_trigger_model():
    draft, _ = prepared()
    draft.category_id.value = "new-category"
    draft.skus[0].price.value = 99
    draft.skus[0].stock.value = 13
    draft.form_data["attributes"] = "Ignored legacy attributes"
    with patch("app.product_preparation.http_json") as request:
        result = refresh_prepared_content(draft, CONFIG, template_key=TEMPLATE)
    request.assert_not_called()
    assert result["reused"]


def test_retranslation_updates_publication_and_plans_in_same_request():
    draft, _ = prepared()
    with patch("app.product_preparation.vision_request_slot", return_value=nullcontext()), patch(
        "app.product_preparation.http_json", return_value=response({"preparation": amazon_bundle()}),
    ) as request:
        result = refresh_prepared_content(draft, CONFIG, template_key=TEMPLATE, force=True)
    request.assert_called_once()
    assert set(result["repaired_blocks"]) == {"publication", "detail_plans.en", "detail_plans.zh-CN"}
    assert result["errors"] == {}
    assert preparation_current(draft, TEMPLATE)


def test_missing_updated_plans_cannot_keep_old_labels_after_listing_edit():
    draft, _ = prepared()
    draft.listing.bullet_points[0].value = "Edited storage"
    with patch("app.product_preparation.vision_request_slot", return_value=nullcontext()), patch(
        "app.product_preparation.http_json", return_value=response({"preparation": {
            "publication": {"bullet_points": ["Edited storage"]},
        }}),
    ) as request:
        result = refresh_prepared_content(draft, CONFIG, template_key=TEMPLATE, ensure_publication=True)
    request.assert_called_once()
    assert "detail_plans.en" in result["errors"]
    assert [item["label"] for item in result["detail_plans"]["en"]["slots"][DETAIL_SLOTS[1]]] == ["removable drawer"]


def test_old_attribute_plan_cannot_be_rebound_as_a_new_listing_plan():
    draft, audit = prepared()
    audit.pop("detail_source_version")
    bind_preparation(draft)
    assert not preparation_current(draft, TEMPLATE)
    assert prepared_detail_plan(audit, audit["source_details"], "en")["mode"] == "inline_source_bound"
    with patch("app.product_preparation.vision_request_slot", return_value=nullcontext()), patch(
        "app.product_preparation.http_json", return_value=response({"preparation": amazon_bundle()}),
    ) as request:
        result = refresh_prepared_content(draft, CONFIG, template_key=TEMPLATE)
    request.assert_called_once()
    assert set(result["repaired_blocks"]) == {"detail_plans.en", "detail_plans.zh-CN"}
    assert preparation_current(draft, TEMPLATE)


def test_generation_reuses_listing_plan_without_a_new_model_request(tmp_path):
    draft, audit = prepared()
    context = context_from_product(draft, tmp_path, template_key=TEMPLATE, image_text_language="zh-CN")
    facts = json.loads(context.product_facts_path.read_text(encoding="utf-8"))
    assert facts["detail_facts_source"] == AMAZON_DETAIL_SOURCE_VERSION
    assert facts["detail_facts"] == audit["source_details"]
    with patch("app.generation.detail_content.http_json") as request:
        plan = prepare_detail_content_plan(sources=facts["detail_facts"], input_images=[], language="zh-CN",
            config=CONFIG, destination=tmp_path, prepared_bundle=facts["preparation"])
    request.assert_not_called()
    assert plan["slots"][DETAIL_SLOTS[0]][0]["label"] == "圆润外壳"


def test_document_import_discards_attribute_response_and_caches_one_request(tmp_path):
    fresh = draft_with_image(tmp_path)
    original = fresh.model_copy(deep=True)
    raw = {"source_fields": {key: "Do not save this summary" for key in AMAZON_ATTRIBUTE_FIELDS},
           "preparation": amazon_bundle()}
    with patch("app.product_preparation.product_image_generation_lock", return_value=nullcontext()), patch(
        "app.product_preparation.vision_request_slot", return_value=nullcontext(),
    ), patch("app.product_preparation.http_json", return_value=response(raw)) as request:
        first, _, audit = prepare_import_product(fresh, "原始证据：抽屉收纳", CONFIG,
            template_key=TEMPLATE, destination=tmp_path / "prepared")
        second, _, retry = prepare_import_product(original, "原始证据：抽屉收纳", CONFIG,
            template_key=TEMPLATE, destination=tmp_path / "prepared")
    request.assert_called_once()
    assert audit["errors"] == {}
    assert retry["reused"]
    assert set(AMAZON_ATTRIBUTE_FIELDS).isdisjoint(first.form_data)
    assert set(AMAZON_ATTRIBUTE_FIELDS).isdisjoint(second.form_data)
    assert "Rounded shell" in audit["source_details"][DETAIL_SLOTS[0]]


def test_image_import_and_processing_keep_atomic_evidence_without_attributes(tmp_path):
    extraction = semantic_extraction()
    extraction.pop("design_inspiration")
    extraction.pop("function")
    extraction["preparation"] = amazon_bundle()
    extraction["preparation"]["publication"].update(
        color_0="Cream White", color_1="Caramel Brown", color_2="Biscuit Yellow", color_3="Charcoal Black",
    )
    facts = _validated_extraction(response(extraction), 1, template_key=TEMPLATE)
    draft = build_draft(facts, template_key=TEMPLATE)
    assert set(AMAZON_ATTRIBUTE_FIELDS).isdisjoint(draft.form_data)
    assert "_processing_detail_sources" not in draft.form_data
    assert draft.form_data["_processing_extraction"]["action_sequences"]
    source = draft_with_image(tmp_path).assets
    with patch("app.product_processing.extract_product", return_value={
        "facts": facts.model_dump(mode="json"), "model": "mock",
    }) as request, patch("app.product_preparation.http_json") as extra:
        imported, _, audit = prepare_import_product(ProductDraft(assets=source), "", CONFIG,
            template_key=TEMPLATE, destination=tmp_path / "prepared")
    request.assert_called_once()
    extra.assert_not_called()
    assert set(AMAZON_ATTRIBUTE_FIELDS).isdisjoint(imported.form_data)
    assert audit["errors"] == {}
    schema = extraction_prompt_schema(TEMPLATE)
    assert "design_inspiration" not in schema["properties"]
    assert "function" not in schema["properties"]
    assert "features" in schema["properties"] and "functions" in schema["properties"]


def test_save_removes_amazon_attributes_without_a_model_call():
    from app.api import product_routes
    from app.api.schemas import ProductPatch
    from tests.test_web_contracts import BatchFormRunTests

    batch, record, draft, db = BatchFormRunTests().make_state()
    batch.template_key = TEMPLATE
    apply_prepared_content(draft, amazon_bundle(), TEMPLATE)
    draft.form_data["attributes"] = "Old hidden summary"
    record.draft = draft.model_dump(mode="json")
    draft.listing.bullet_points[0] = SourceField(value="Manual storage", source=FieldSource.MANUAL)
    with patch.object(product_routes, "sync_product_children"), patch(
        "app.product_preparation.refresh_prepared_content",
    ) as request:
        result = product_routes.patch_product(record.id, ProductPatch(version=1, draft=draft), db, "test-user")
    request.assert_not_called()
    assert "attributes" not in result.form_data
    assert result.form_data["_preparation"]["refresh_pending"]
    assert result.listing.bullet_points[0].value == "Manual storage"


@pytest.mark.parametrize("value", ["Manual storage copy.", ""])
def test_saved_manual_listing_fields_survive_subsequent_preparation(value):
    from app.api import product_routes
    from app.api.schemas import ProductPatch
    from tests.test_web_contracts import BatchFormRunTests

    batch, record, draft, db = BatchFormRunTests().make_state()
    batch.template_key = TEMPLATE
    apply_prepared_content(draft, amazon_bundle(), TEMPLATE)
    record.draft = draft.model_dump(mode="json")
    for target in [*draft.listing.bullet_points, draft.listing.description, draft.listing.search_terms]:
        target.value, target.source, target.confirmed = value, FieldSource.MANUAL, True
    with patch.object(product_routes, "sync_product_children"):
        result = product_routes.patch_product(record.id, ProductPatch(version=1, draft=draft), db, "test-user")
    restored = ProductDraft.model_validate(result.model_dump(mode="json"))
    apply_prepared_content(restored, amazon_bundle(), TEMPLATE)
    for target in [*restored.listing.bullet_points, restored.listing.description, restored.listing.search_terms]:
        assert target.value == value
        assert target.source == FieldSource.MANUAL and target.confirmed


def test_confirmed_run_updates_listing_plans_beside_reference_collection(tmp_path):
    from app.pipeline.stages import _collect_with_preparation

    draft, _ = prepared()
    draft.listing.bullet_points[0].value = "Drawer storage for pens."
    context = context_from_product(draft, tmp_path, template_key=TEMPLATE, allow_pending_preparation=True)
    repair_started, collection_started = Event(), Event()
    raw = amazon_bundle()
    raw["publication"]["bullet_points"][0] = "Drawer storage for pens."
    for language in ("en", "zh-CN"):
        raw["detail_plans"][language]["slots"][DETAIL_SLOTS[1]][0]["source_quote"] = "Drawer storage for pens."

    def repair(*args, **kwargs):
        repair_started.set()
        assert collection_started.wait(5)
        return response({"preparation": raw})

    def collect(_):
        assert repair_started.wait(5)
        collection_started.set()
        return {"combined_count": 2}, []

    with patch("app.config.load_dotenv", return_value=CONFIG), patch(
        "app.product_preparation.vision_request_slot", return_value=nullcontext(),
    ), patch("app.product_preparation.http_json", side_effect=repair) as request:
        result, issues = _collect_with_preparation(context, collect)
    request.assert_called_once()
    assert not issues
    updated = ProductDraft.model_validate(result["prepared_draft"])
    assert preparation_current(updated, TEMPLATE)
    assert "Drawer storage for pens." in updated.form_data["_preparation"]["source_details"][DETAIL_SLOTS[1]]
    assert updated.form_data["_preparation"]["errors"] == {}


def test_manual_listing_offsets_reference_actual_field_including_whitespace():
    draft = ProductDraft()
    draft.listing.bullet_points[1] = SourceField(
        value="  Rounded shell with bunny ears.  ", source=FieldSource.MANUAL)
    audit = apply_prepared_content(draft, amazon_bundle(), TEMPLATE)
    item = audit["detail_plans"]["en"]["slots"][DETAIL_SLOTS[0]][0]
    actual = draft.listing.bullet_points[1].value
    assert actual[item["source_start"]:item["source_end"]] == item["source_quote"]
    assert item["source_start"] == 2


def test_amazon_extraction_requests_atomic_facts_and_listing_in_one_call(tmp_path):
    source = draft_with_image(tmp_path).assets[0]
    raw = semantic_extraction()
    raw.pop("design_inspiration")
    raw.pop("function")
    raw["preparation"] = amazon_bundle()
    with patch("app.product_processing.vision_request_slot", return_value=nullcontext()), patch(
        "app.product_processing.http_json", return_value=response(raw),
    ) as request, patch("app.product_processing.verify_printed_title", return_value={"status": "matched"}):
        extracted = extract_product([source.path], CONFIG, template_key=TEMPLATE)
    request.assert_called_once()
    assert extracted["facts"]["design_inspiration"] == ""
    assert extracted["facts"]["features"] and extracted["facts"]["action_sequences"]
    assert extracted["facts"]["preparation"]["publication"]["bullet_points"]
    prompt = request.call_args.kwargs["payload"]["messages"][0]["content"][0]["text"]
    assert "Do NOT generate attributes" in prompt
    assert "listing.bullet_points.N" in prompt
