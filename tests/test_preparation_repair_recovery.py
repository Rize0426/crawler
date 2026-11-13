"""Failed ingestion preparation can be repaired and confirmed for another run."""

import json
from contextlib import nullcontext
from copy import deepcopy
from unittest.mock import Mock, patch

import pytest
from fastapi import HTTPException

from app.api import product_routes
from app.api import batch_workflow_routes as workflow_routes
from app.api.schemas import BatchRunRequest
from app.domain.contracts import ProductDraft, ProductStatus
from app.pipeline.retrieval_seed import resolve_retrieval_seed
from app.pipeline.stages import _collect_with_preparation
from app.product_preparation import (
    apply_prepared_content, preparation_block_current, preparation_current,
    preparation_needs_refresh, refresh_prepared_content,
)
from app.product_sources import source_route_for_source
from tests.test_deferred_preparation import pending_context
from tests.test_unified_preparation import CONFIG, TEMPLATE, bundle, response


def form_run_state(**kwargs):
    from tests.test_web_contracts import BatchFormRunTests

    return BatchFormRunTests().make_state(**kwargs)


@pytest.mark.parametrize("style", ["chat_completions", "responses"])
@pytest.mark.parametrize("wrapped", [False, True])
def test_repair_accepts_explicit_blocks_with_or_without_wrapper(style, wrapped):
    draft = ProductDraft()
    original = bundle()
    del original["retrieval"]["en"]
    apply_prepared_content(draft, original, TEMPLATE)
    previous = deepcopy(draft.form_data["_preparation"])
    assert preparation_needs_refresh(draft, TEMPLATE)
    repaired = {"retrieval": {"en": bundle()["retrieval"]["en"]}}
    payload = {"preparation": repaired} if wrapped else repaired
    result = response(payload) if style == "chat_completions" else {
        "output": [{"type": "message", "content": [
            {"type": "output_text", "text": json.dumps(payload)},
        ]}],
    }
    config = {
        **CONFIG, "AIHUB_PRODUCT_PROCESSING_API_STYLE": style,
        "AIHUB_PRODUCT_PROCESSING_BASE_URL": "https://processing.invalid/v1",
    }
    with patch("app.product_preparation.vision_request_slot", return_value=nullcontext()), patch(
        "app.product_preparation.http_json", return_value=result,
    ) as request:
        audit = refresh_prepared_content(draft, config, template_key=TEMPLATE)
    request.assert_called_once()
    assert audit["status"] == "ready"
    assert audit["repaired_blocks"] == ["retrieval.en"]
    assert audit["detail_plans"] == previous["detail_plans"]
    assert audit["retrieval"]["zh-CN"] == previous["retrieval"]["zh-CN"]
    sent = request.call_args.kwargs["payload"]
    prompt = sent["messages"][0]["content"][0]["text"] if style == "chat_completions" else sent["input"][0]["content"][0]["text"]
    assert 'including the outer preparation key' in prompt
    assert '"preparation": {"retrieval": {"en":' in prompt
    assert '"detail_plans":' not in prompt


def test_dependency_changes_do_not_hide_existing_failed_blocks():
    draft = ProductDraft()
    original = bundle()
    del original["retrieval"]["en"]
    apply_prepared_content(draft, original, TEMPLATE)
    draft.listing.description.value = "Changed copy"
    with patch("app.product_preparation.vision_request_slot", return_value=nullcontext()), patch(
        "app.product_preparation.http_json", return_value=response({"preparation": bundle()}),
    ):
        audit = refresh_prepared_content(draft, CONFIG, template_key=TEMPLATE)
    assert set(audit["repaired_blocks"]) == {"publication", "retrieval.en"}
    assert audit["status"] == "ready"


@pytest.mark.parametrize("invalid", [
    {}, {"source_fields": {"title": "Wrong response"}},
    {"preparation": None, "retrieval": bundle()["retrieval"]},
])
def test_invalid_repair_does_not_mutate_saved_results(invalid):
    draft = ProductDraft()
    apply_prepared_content(draft, bundle(), TEMPLATE)
    draft.title.value = "Changed title"
    previous = draft.model_dump(mode="json")
    with patch("app.product_preparation.vision_request_slot", return_value=nullcontext()), patch(
        "app.product_preparation.http_json", return_value=response(invalid),
    ), pytest.raises(ValueError, match="preparation"):
        refresh_prepared_content(draft, CONFIG, template_key=TEMPLATE)
    assert draft.model_dump(mode="json") == previous


def test_failed_query_repair_does_not_collect_with_stale_input(tmp_path):
    draft, context = pending_context(tmp_path, queries_stale=True)
    collect = Mock(side_effect=AssertionError("stale query reached collection"))
    with patch("app.config.load_dotenv", return_value=CONFIG), patch(
        "app.product_preparation.vision_request_slot", return_value=nullcontext(),
    ), patch("app.product_preparation.http_json", return_value=response({"source_fields": {}})) as request:
        data, issues = _collect_with_preparation(context, collect)
    collect.assert_not_called()
    request.assert_called_once()
    assert [issue.code for issue in issues] == ["PREPARATION_RETRIEVAL_PENDING"]
    assert "preparation" in issues[0].message
    saved = ProductDraft.model_validate(data["prepared_draft"])
    assert saved.title == draft.title
    assert saved.form_data["_preparation"]["retrieval"] == draft.form_data["_preparation"]["retrieval"]
    assert not preparation_block_current(saved, "retrieval.en", TEMPLATE)


def test_successful_query_repair_rebuilds_input_before_collection(tmp_path):
    _, context = pending_context(tmp_path, queries_stale=True)

    def collect(updated):
        seed = resolve_retrieval_seed(updated, source_route_for_source(updated.product_source), CONFIG)
        assert seed["resolution_source"] == "ingestion_preparation"
        return {"combined_count": 2}, []

    with patch("app.config.load_dotenv", return_value=CONFIG), patch(
        "app.product_preparation.vision_request_slot", return_value=nullcontext(),
    ), patch("app.product_preparation.http_json", return_value=response(bundle())) as request, patch(
        "app.pipeline.retrieval_seed.http_json",
    ) as extra:
        data, issues = _collect_with_preparation(context, collect)
    request.assert_called_once()
    extra.assert_not_called()
    assert not issues
    assert data["combined_count"] == 2
    assert preparation_current(ProductDraft.model_validate(data["prepared_draft"]), TEMPLATE)


@pytest.mark.parametrize("status", ["failed", "completed_with_blockers"])
def test_failed_product_can_be_reconfirmed_and_run_after_validation(status):
    batch, record, draft, db = form_run_state(
        batch_status="completed_with_blockers", product_status=status,
    )
    batch.template_key = TEMPLATE
    apply_prepared_content(draft, bundle(), TEMPLATE)
    draft.title.value = "Updated product title"
    record.draft = draft.model_dump(mode="json")
    with patch.object(product_routes, "refresh_batch_status"):
        confirmed = product_routes.confirm_product(record.id, db, "test-user")
    assert confirmed.status == ProductStatus.READY
    assert record.version == 2
    assert not preparation_current(confirmed, TEMPLATE)
    with patch.object(workflow_routes, "_snapshot_generation_inputs") as snapshot, patch.object(
        workflow_routes, "prepare_product_dispatch", return_value="dispatch-token",
    ), patch.object(workflow_routes, "publish_product_dispatch") as dispatch:
        workflow_routes.run_batch(batch.id, BatchRunRequest(), db, "test-user")
    snapshot.assert_called_once()
    dispatch.assert_called_once_with(record.id, "dispatch-token")
    assert record.status == "queued"


@pytest.mark.parametrize("status", ["failed", "completed_with_blockers"])
def test_reconfirmation_still_rejects_invalid_business_data(status):
    _, record, draft, db = form_run_state(
        batch_status="completed_with_blockers", product_status=status,
    )
    draft.spu.value = None
    record.draft = draft.model_dump(mode="json")
    with pytest.raises(HTTPException) as error:
        product_routes.confirm_product(record.id, db, "test-user")
    assert error.value.status_code == 422
    assert record.status == status
    assert not db.committed
