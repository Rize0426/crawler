"""Saved edits are local; publication repair runs with reference collection."""

import json
from copy import deepcopy
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from app.api.validation import validate_products
from app.domain.contracts import IssueLevel, ProductDraft, ProductStatus
from app.http_client import HttpRequestError
from app.pipeline.context import context_from_product
from app.pipeline.stages import _collect_with_preparation
from app.product_preparation import apply_prepared_content, preparation_current
from tests.test_unified_preparation import CONFIG, TEMPLATE, bundle, draft_with_image


def pending_context(root, *, queries_stale=False):
    draft = draft_with_image(root)
    apply_prepared_content(draft, bundle(), TEMPLATE)
    if queries_stale:
        draft.core_keyword.value = "New specific storage category"
    else:
        draft.listing.description.value = "Changed publication description"
    context = context_from_product(draft, root / "run", template_key=TEMPLATE, allow_pending_preparation=True)
    return draft, context


def test_copy_repair_and_reference_collection_overlap(tmp_path):
    _, context = pending_context(tmp_path)
    repair_started, collection_started = Event(), Event()

    def repair(draft, *_args, **kwargs):
        assert kwargs["ensure_publication"]
        repair_started.set()
        assert collection_started.wait(5), "collection did not run beside repair"
        apply_prepared_content(draft, bundle(), TEMPLATE)

    def collect(_context):
        assert repair_started.wait(5), "repair did not start"
        collection_started.set()
        return {"combined_count": 3}, []

    with patch("app.config.load_dotenv", return_value=CONFIG), patch(
        "app.product_preparation.refresh_prepared_content", side_effect=repair,
    ) as request:
        data, issues = _collect_with_preparation(context, collect)
    request.assert_called_once()
    assert not issues
    assert data["combined_count"] == 3
    prepared = ProductDraft.model_validate(data["prepared_draft"])
    assert preparation_current(prepared, TEMPLATE)
    frozen = json.loads(context.product_facts_path.read_text(encoding="utf-8"))
    assert frozen["preparation"]["current"]


def test_stale_queries_are_refreshed_before_collection(tmp_path):
    _, context = pending_context(tmp_path, queries_stale=True)
    order = []

    def repair(draft, *_args, **_kwargs):
        order.append("repair")
        apply_prepared_content(draft, bundle(), TEMPLATE)

    def collect(updated):
        assert order == ["repair"]
        assert json.loads(updated.product_facts_path.read_text(encoding="utf-8"))["preparation"]["current"]
        order.append("collect")
        return {}, []

    with patch("app.config.load_dotenv", return_value=CONFIG), patch(
        "app.product_preparation.refresh_prepared_content", side_effect=repair,
    ):
        _, issues = _collect_with_preparation(context, collect)
    assert not issues
    assert order == ["repair", "collect"]


def test_failed_repair_keeps_references_and_does_not_recollect_on_retry(tmp_path):
    _, context = pending_context(tmp_path)
    collect = Mock(return_value=({"combined_count": 2}, []))
    with patch("app.config.load_dotenv", return_value=CONFIG), patch(
        "app.product_preparation.refresh_prepared_content", side_effect=HttpRequestError("unavailable"),
    ):
        data, issues = _collect_with_preparation(context, collect)
        assert data["combined_count"] == 2
        assert issues[0].code == "PREPARATION_PUBLICATION_PENDING"
        failed_draft = ProductDraft.model_validate(data["prepared_draft"])
        assert "repair_error" in failed_draft.form_data["_preparation"]
        _, retried_issues = _collect_with_preparation(context, collect)
    assert retried_issues
    collect.assert_called_once()


def test_disabled_references_still_refresh_publication(tmp_path):
    _, context = pending_context(tmp_path, queries_stale=True)

    def repair(draft, *_args, **_kwargs):
        apply_prepared_content(draft, bundle(), TEMPLATE)

    with patch("app.config.load_dotenv", return_value={**CONFIG, "EXTERNAL_REFERENCES_ENABLED": "false"}), patch(
        "app.product_preparation.refresh_prepared_content", side_effect=repair,
    ) as request:
        data, issues = _collect_with_preparation(context, lambda _: ({"reason": "external_references_disabled"}, []))
    request.assert_called_once()
    assert not issues
    assert data["reason"] == "external_references_disabled"


def test_current_copy_and_legacy_drafts_do_not_request_repair(tmp_path):
    draft = draft_with_image(tmp_path)
    apply_prepared_content(draft, bundle(), TEMPLATE)
    context = context_from_product(draft, tmp_path / "run", template_key=TEMPLATE)
    with patch("app.config.load_dotenv", return_value=CONFIG), patch(
        "app.product_preparation.refresh_prepared_content",
    ) as request:
        _collect_with_preparation(context, lambda _: ({}, []))
        draft.form_data.pop("_preparation")
        context.product_draft_path.write_text(draft.model_dump_json(), encoding="utf-8")
        _collect_with_preparation(context, lambda _: ({}, []))
    request.assert_not_called()


def test_deferred_validation_keeps_business_data_errors_strict():
    from tests.test_web_contracts import BatchFormRunTests

    _, _, draft, _ = BatchFormRunTests().make_state()
    draft.form_data["_preparation"] = {"status": "needs_review"}
    draft.listing.english_title.value = "中文标题"
    draft.category_id.value = None
    draft.skus[0].spec_1.value = "color:紫色"
    deferred = validate_products([draft], defer_preparation=True)
    assert any(issue.code == "TITLE_FORMAT" and issue.level == IssueLevel.WARNING for issue in deferred)
    assert any(issue.code == "SPEC_LANGUAGE" and issue.level == IssueLevel.WARNING for issue in deferred)
    assert any(issue.field == "category_id" and issue.level == IssueLevel.ERROR for issue in deferred)
    strict = validate_products([draft])
    assert any(issue.code == "TITLE_FORMAT" and issue.level == IssueLevel.ERROR for issue in strict)

@pytest.mark.parametrize("template_key", [
    "amazon-us-v1", "douyin-miaoshou-v1", "miaoshou-crossborder-v1",
])
def test_all_templates_defer_publication_updates_but_keep_stock_errors_strict(template_key):
    from tests.test_web_contracts import BatchFormRunTests

    _, _, draft, _ = BatchFormRunTests().make_state()
    draft.form_data["_preparation"] = {"status": "needs_review"}
    draft.skus[0].stock.value = None
    deferred = validate_products([draft], template_key, defer_preparation=True)
    assert any(issue.code == "PREPARATION_PUBLICATION_PENDING" and issue.level == IssueLevel.WARNING
               for issue in deferred)
    assert any(issue.field == "skus.0.stock" and issue.level == IssueLevel.ERROR for issue in deferred)
    strict = validate_products([draft], template_key)
    assert any(issue.code == "PREPARATION_PUBLICATION_PENDING" and issue.level == IssueLevel.ERROR
               for issue in strict)


def test_legacy_crossborder_save_defers_translation(tmp_path):
    from app.api import product_routes
    from app.api.schemas import ProductPatch
    from tests.test_web_contracts import BatchFormRunTests

    batch, record, draft, db = BatchFormRunTests().make_state()
    batch.template_key = "miaoshou-crossborder-v1"
    draft.form_data["publication_template"] = batch.template_key
    record.draft = draft.model_dump(mode="json")
    draft.main_image_title.value = "新商品名称"
    with patch.object(product_routes, "sync_product_children"), patch(
        "app.export.crossborder.adapt_crossborder_copy",
    ) as adapter, patch("app.product_preparation.refresh_prepared_content") as repair:
        saved = product_routes.patch_product(record.id, ProductPatch(version=1, draft=draft), db, "test-user")
    adapter.assert_not_called()
    repair.assert_not_called()
    assert saved.form_data["_preparation"]["refresh_pending"]
    assert not preparation_current(saved, batch.template_key)
    context = context_from_product(saved, tmp_path / "run", template_key=batch.template_key,
        allow_pending_preparation=True)
    assert context.product_draft_path.is_file()
    with pytest.raises(ValueError, match="跨境英文文案"):
        context_from_product(saved, tmp_path / "strict", template_key=batch.template_key)


def test_worker_writes_repaired_copy_without_overwriting_status_or_versions():
    from app.worker.actors import _apply_stage_data

    draft = ProductDraft(status=ProductStatus.COLLECTING)
    apply_prepared_content(draft, bundle(), TEMPLATE)
    record = SimpleNamespace(draft=draft.model_dump(mode="json"))
    prepared = draft.model_copy(deep=True)
    prepared.title.value = "Prepared title"
    prepared.status = ProductStatus.DRAFT
    with patch("app.api.service.sync_product_children"):
        _apply_stage_data(Mock(), record, "collect_candidates", {"prepared_draft": prepared.model_dump(mode="json")})
        assert record.draft["title"]["value"] == "Prepared title"
        assert record.draft["status"] == ProductStatus.COLLECTING
        prepared.version += 1
        snapshot = deepcopy(record.draft)
        with pytest.raises(ValueError, match="版本"):
            _apply_stage_data(Mock(), record, "collect_candidates", {"prepared_draft": prepared.model_dump(mode="json")})
    assert record.draft == snapshot


def test_missing_required_title_is_repaired_even_with_current_signature():
    from app.product_preparation import bind_preparation, preparation_needs_refresh

    draft = ProductDraft()
    apply_prepared_content(draft, bundle(), TEMPLATE)
    draft.title.value = None
    bind_preparation(draft)
    assert preparation_current(draft, TEMPLATE)
    assert preparation_needs_refresh(draft, TEMPLATE)


def test_fixed_color_description_can_explicitly_deny_options():
    from app.generation.text import generation_contract_violations

    facts = {"sku_count": 1, "component_colors": ["Purple", "White"]}
    description = "A fixed color combination of Purple and White, with no selectable color options."
    assert generation_contract_violations({"description": description}, facts) == []
    assert generation_contract_violations({"description": description + " Choose a color."}, facts)


def test_old_palette_specs_are_reduced_locally_but_manual_values_are_preserved():
    from app.domain.contracts import FieldSource
    from app.domain.main_image import normalize_primary_sku_color

    for manual in (False, True):
        draft = ProductDraft(component_colors=["Caramel Brown", "Cream White"])
        draft.skus[0].sku_spec_name.value = "Color"
        draft.skus[0].spec_1.value = "Caramel Brown, Cream White"
        if manual:
            draft.skus[0].spec_1.source = FieldSource.MANUAL
        normalize_primary_sku_color(draft, "miaoshou-crossborder-v1")
        expected = "Caramel Brown, Cream White" if manual else "Caramel Brown"
        assert draft.skus[0].spec_1.value == expected


def test_unexpected_background_timeout_cannot_become_an_infinite_wait(tmp_path):
    _, context = pending_context(tmp_path)
    with patch("app.config.load_dotenv", return_value=CONFIG), patch(
        "app.product_preparation.refresh_prepared_content", side_effect=TimeoutError("unexpected"),
    ), pytest.raises(TimeoutError, match="unexpected"):
        _collect_with_preparation(context, lambda _: ({}, []))
