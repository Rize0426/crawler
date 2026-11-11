"""Reference failures preserve original-image generation without weakening relevance."""

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import pytest
from PIL import Image

from app.domain.contracts import AssetRole, InputAsset, IssueLevel, ProductDraft, StepStatus
from app.generation.images import generate_detail_image
from app.generation.rate_limit import ImageGenerationCancelled
from app.http_client import HttpRequestError
from app.pipeline.context import context_from_product
from app.pipeline import stages
from app.pipeline.retrieval_seed import RetrievalSeedError
from app.product_sources import TaobaoCollectionError
from app.single_image_generation import service
from app.vision.contracts import ExternalReferenceUnavailable, VisionRateLimited, VisionTransientFailure
from app.vision.reference_service import optional_generation_references, ensure_generation_references
from tests.test_reference_retry_limits import _Session


def original_image(root: Path) -> Path:
    image = root / "inputs" / "main.jpg"
    image.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (80, 80), "blue").save(image)
    return image


def batch_context(root: Path):
    main = original_image(root)
    product = ProductDraft(assets=[
        InputAsset(role=AssetRole.MAIN, path=str(main), filename=main.name, mime_type="image/jpeg",
                   width=80, height=80, sha256="a" * 64),
    ])
    product.form_data = {"title_en": "Windmill House Model", "search_keyword_en": "windmill house model"}
    product.main_image_subtitle.value = "hand crank windmill desk ornament"
    return context_from_product(
        product, root / "output", template_key="amazon-us-v1", image_text_language="en",
        requested_image_slot="01_lifestyle_atmosphere",
    ), main


@pytest.mark.parametrize("error", [
    ExternalReferenceUnavailable("all candidates rejected"),
    HttpRequestError("download failed", status_code=503),
    TaobaoCollectionError("access gate"),
    VisionRateLimited("reference review busy"),
    VisionTransientFailure("reference review unavailable"),
])
def test_acquisition_failure_records_empty_selection_and_real_reason(tmp_path, error):
    main = original_image(tmp_path)
    cache = tmp_path / "reference_preparation_cache.json"
    cache.write_text("{}", encoding="utf-8")
    with optional_generation_references(tmp_path, [main]):
        raise error
    selection = json.loads((tmp_path / "reference_selection.json").read_text(encoding="utf-8"))
    assert selection["selection_mode"] == "input_main_only"
    assert selection["selected_files"] == []
    assert selection["fallback_reason"] == str(error)
    assert not cache.exists()
    with optional_generation_references(tmp_path, [main]):
        pass
    assert (tmp_path / "reference_generation_fallback.json").exists()
    (tmp_path / "reference_selection.json").write_text('{"selected_files":["external.jpg"]}', encoding="utf-8")
    with optional_generation_references(tmp_path, [main]):
        pass
    assert not (tmp_path / "reference_generation_fallback.json").exists()


@pytest.mark.parametrize("change", ["none", "main", "candidates", "intent", "explicit", "source", "refresh"])
def test_reference_fallback_reused_until_evidence_changes(tmp_path, change):
    from contextlib import nullcontext
    from app.pipeline.reference_retry import invalidate_reference_retry

    main = original_image(tmp_path)
    candidate_file = tmp_path / "reference_candidate_pool.json"
    candidate_file.write_text("[]", encoding="utf-8")
    options = dict(explicit_paths=[], candidate_file=candidate_file, destination=tmp_path,
                   config={}, source="amazon", input_images=[main])
    with patch("app.generation.rate_limit.product_image_generation_lock", return_value=nullcontext()), patch(
        "app.vision.reference_service._ensure_generation_references",
        side_effect=ExternalReferenceUnavailable("all candidates rejected"),
    ) as acquire:
        assert ensure_generation_references(**options) == []
        assert ensure_generation_references(**options) == []
        acquire.assert_called_once()
        if change == "main":
            Image.new("RGB", (80, 80), "green").save(main)
        elif change == "candidates":
            candidate_file.write_text('[{"id":"NEW"}]', encoding="utf-8")
        elif change == "intent":
            (tmp_path / "retrieval_intent.json").write_text('{"queries":["new"]}', encoding="utf-8")
        elif change == "explicit":
            options["explicit_paths"] = [main]
        elif change == "source":
            options["source"] = "taobao"
        elif change == "refresh":
            invalidate_reference_retry(tmp_path, "references")
        assert ensure_generation_references(**options) == []
        assert acquire.call_count == (1 if change == "none" else 2)
    fallback = json.loads((tmp_path / "reference_generation_fallback.json").read_text(encoding="utf-8"))
    assert fallback["fingerprint"]
    assert fallback["fallback_reason"] == "all candidates rejected"


def test_batch_retry_and_other_slots_do_not_repeat_failed_reference_acquisition(tmp_path):
    context, _main = batch_context(tmp_path)
    with patch("app.config.load_dotenv", return_value={}), patch(
        "app.vision.reference_service._ensure_generation_references",
        side_effect=ExternalReferenceUnavailable("empty candidate pool"),
    ) as acquire, patch("app.generation.images.generate_detail_image", return_value={"ok": True}):
        assert stages.generate_images(context).status == StepStatus.SUCCEEDED
        context.requested_image_slot = "02_detail_closeup"
        assert stages.generate_images(context).status == StepStatus.SUCCEEDED
        context.requested_image_slot = "01_lifestyle_atmosphere"
        assert stages.generate_images(context).status == StepStatus.SUCCEEDED
    acquire.assert_called_once()
    audit = json.loads((context.output_dir / "image_input_audit.json").read_text(encoding="utf-8"))
    assert audit["reference_role"] == "input_main_only"
    assert audit["reference_fallback_reason"] == "empty candidate pool"


def test_fallback_requires_original_and_preserves_cancellation_and_storage_errors(tmp_path):
    with pytest.raises(ExternalReferenceUnavailable):
        with optional_generation_references(tmp_path, [tmp_path / "missing.jpg"]):
            raise ExternalReferenceUnavailable("empty")
    main = original_image(tmp_path)
    with pytest.raises(ImageGenerationCancelled):
        with optional_generation_references(tmp_path, [main], cancel_check=lambda: True):
            raise ExternalReferenceUnavailable("empty")
    for error in (InterruptedError("cancelled"), OSError("disk full"), ValueError("invalid schema")):
        with pytest.raises(type(error)):
            with optional_generation_references(tmp_path, [main]):
                raise error
    assert not (tmp_path / "reference_generation_fallback.json").exists()


def test_generator_rejects_missing_inputs_and_keeps_action_only_reference_role(tmp_path):
    main = original_image(tmp_path)
    missing = tmp_path / "missing.jpg"
    with patch("app.generation.images._generate_image_from_references", return_value={"ok": True}) as generate:
        for inputs, options in (
            ([], {}),
            ([missing], {}),
            ([main], {"external_reference_paths": [missing]}),
            ([main], {"action_reference_paths": [missing]}),
        ):
            result = generate_detail_image({}, "prompt", tmp_path / "out.jpg", inputs, **options)
            assert not result["ok"]
            assert result["attempts"] == 0
        generate.assert_not_called()
        action = tmp_path / "action.jpg"
        Image.new("RGB", (80, 80), "red").save(action)
        result = generate_detail_image(
            {}, "prompt", tmp_path / "out.jpg", [main], action_reference_paths=[action],
        )
        assert result["ok"]
        assert generate.call_args.args[3] == [main, action]
        assert generate.call_args.kwargs["reference_mode"] == "input_main_plus_action_references"


@pytest.mark.parametrize("browser_audit", [
    {"returncode": 0, "stop_reason": "search_completed"},
    {"returncode": 1, "stop_reason": "access_gate", "page_audits": [{"http_status": 503}]},
])
def test_batch_empty_or_blocked_search_continues_through_ranking_to_generation(tmp_path, browser_audit):
    context, main = batch_context(tmp_path)
    progress = []
    context.progress_callback = progress.append
    with patch("app.config.load_dotenv", return_value={}), patch(
        "app.pipeline.search.fetch_es_candidates", return_value=[],
    ), patch(
        "app.product_sources.amazon.cli.run_browser_collection",
        return_value=([{"id": "TRAY", "title": "Round Miniature Movement Tray"}], browser_audit),
    ) as browser, patch("app.generation.images.generate_detail_image", return_value={"ok": True}) as generate:
        collected = stages.collect_candidates(context)
        ranked = stages.rank_candidates(context)
        generated = stages.generate_images(context)
    assert collected.status == ranked.status == generated.status == StepStatus.SUCCEEDED
    assert not any(issue.level == IssueLevel.ERROR for issue in collected.issues)
    assert json.loads((context.output_dir / "reference_candidate_pool.json").read_text()) == []
    assert generated.data["images"][0]["ok"]
    assert generate.call_args.args[3] == [main]
    assert generate.call_args.kwargs["external_reference_paths"] == []
    assert "@图片2 至 @图片1" not in generate.call_args.args[1]
    audit = json.loads((context.output_dir / "image_input_audit.json").read_text(encoding="utf-8"))
    assert audit["reference_role"] == "input_main_only"
    assert audit["reference_fallback_reason"]
    assert browser.call_args.args[1] == ["windmill house model", "hand crank windmill desk ornament"]
    browser.assert_called_once()
    assert any(event.get("state") == "searching_amazon" for event in progress)
    fallback = next(event for event in progress if event.get("state") == "generating_without_references")
    assert fallback["reference_mode"] == "input_main_only"
    assert fallback["reference_count"] == 0
    assert "Amazon" in fallback["reference_message"]
    assert "无外部参考图生图" in fallback["reference_message"]


def test_missing_query_writes_empty_artifacts_and_still_generates(tmp_path):
    context, main = batch_context(tmp_path)
    with patch("app.config.load_dotenv", return_value={}), patch(
        "app.pipeline.retrieval_seed.resolve_retrieval_seed", side_effect=RetrievalSeedError("no source-language query"),
    ) as resolve, patch("app.generation.images.generate_detail_image", return_value={"ok": True}) as generate:
        assert stages.collect_candidates(context).status == StepStatus.SUCCEEDED
        assert stages.rank_candidates(context).status == StepStatus.SUCCEEDED
        assert stages.generate_images(context).status == StepStatus.SUCCEEDED
    resolve.assert_called_once()
    assert json.loads((context.output_dir / "top10.json").read_text()) == []
    assert generate.call_args.args[3] == [main]


@pytest.mark.parametrize("failure_stage", ["collect", "download"])
def test_web_service_fallback_generates_six_slots_and_retry_reuses_mode(tmp_path, failure_stage):
    main = original_image(tmp_path)
    job = SimpleNamespace(
        id=uuid4(), status="queued", input_path=str(main), stage_snapshot={},
        retry_count=0, retry_slot=None, next_retry_at=None,
        error_code=None, error_message=None, image_text_language="en",
        result={}, upload_to_oss=False,
    )
    description = {
        "product_title_en": "Windmill House Model",
        "search_keyword_en": "windmill house model",
        "product_description_en": "Hand-cranked windmill house model",
    }
    def main_result(output, *_args, **_kwargs):
        return {"ok": True, "output": str(output), "attempts": 0}

    def detail_result(_config, _prompt, output, *_args, **_kwargs):
        return {"ok": True, "output": str(output), "attempts": 1}

    error = ExternalReferenceUnavailable(f"{failure_stage} unavailable")
    raw_top = {"id": "WINDMILL", "title": "Windmill House Model"}
    with patch.object(service, "SessionLocal", side_effect=lambda: _Session(job)), patch.object(
        service, "load_dotenv", return_value={},
    ), patch.object(service, "describe_single_product_image", return_value=description), patch.object(
        service, "collect_top_product", return_value=(raw_top, "amazon", []),
        side_effect=error if failure_stage == "collect" else None,
    ) as collect, patch.object(service, "download_reference_candidates", side_effect=error) as download, patch.object(
        service, "generate_local_product_main_image", side_effect=main_result,
    ) as generate_main, patch.object(
        service, "generate_detail_image", side_effect=detail_result,
    ) as generate_detail, patch.object(
        service, "_register_file", side_effect=lambda *_args, **_kwargs: SimpleNamespace(id=uuid4()),
    ):
        service.execute_single_image_job(job.id)
        assert job.status == "completed", (job.error_code, job.error_message)
        assert job.result["images_ok"] == 6
        assert generate_main.call_count == 2
        text_main_call = next(call for call in generate_main.call_args_list
                              if call.kwargs["slot"] == "00_product_main_text")
        assert text_main_call.kwargs["template_fields"]["language"] == "en"
        assert text_main_call.kwargs["template_fields"]["main_image_title"] == "Windmill House Model"
        assert text_main_call.kwargs["template_fields"]["dimensions_mm"] == []
        if failure_stage == "download":
            assert "supplement_reviewer" in download.call_args.kwargs
        assert generate_detail.call_count == 4
        for call in generate_detail.call_args_list:
            assert call.args[3] == [main]
            assert call.kwargs["external_reference_paths"] == []
        assert job.stage_snapshot["reference_mode"] == "input_main_only"
        assert job.stage_snapshot["top1"]["reference_fallback_reason"] == str(error)
        assert json.loads((tmp_path / "top1.json").read_text(encoding="utf-8"))["reference_fallback_reason"] == str(error)
        job.status = "queued"
        job.retry_slot = "02_detail_closeup"
        service.execute_single_image_job(job.id)
        assert job.status == "completed"
        assert generate_detail.call_count == 5
        collect.assert_called_once()
        assert download.call_count == (0 if failure_stage == "collect" else 1)
