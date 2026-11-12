"""Evidence contracts for arbitrary layouts and bounded native-resolution refinement."""

import copy
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import pytest
from PIL import Image
from pydantic import ValidationError

from app.generation.rate_limit import ImageGenerationCancelled
from app.http_client import HttpRequestError
from app.pipeline.context import context_from_product
from app.product_processing import ProductExtraction, build_draft, extract_product, prepare_product
from tests.test_product_processing import semantic_extraction


CONFIG = {"AIHUB_IMAGE_BASE_URL": "https://test.invalid/v1", "AIHUB_IMAGE_API_KEY": "test"}


def test_semantic_title_ignores_larger_slogan_and_needs_exact_source():
    payload = semantic_extraction()
    payload["title_block"].update(
        text="让快乐发生\n小狗护食员", selected_text="小狗护食员",
        spans=[{"text": "让快乐发生", "font_height": .1}, {"text": "小狗护食员", "font_height": .02}],
    )
    facts = ProductExtraction.model_validate(payload)
    assert facts.product_name == "小狗护食员"
    payload["title_block"]["selected_text"] = "创意宠物玩具"
    with pytest.raises(ValidationError, match="excerpt"):
        ProductExtraction.model_validate(payload)


@pytest.mark.parametrize("heading", ["使用方法", "按压前后", "玩法演示", ""])
def test_actions_do_not_require_literal_heading(heading):
    payload = semantic_extraction()
    sequence = payload["action_sequences"][0]
    sequence["text"] = sequence["text"].replace(sequence["heading"], heading)
    sequence["heading"] = heading
    facts = ProductExtraction.model_validate(payload)
    assert facts.function == "按压前方骨头造型按键；前爪随之转动；松手后复位"
    assert facts.action_story is None
    assert facts.action_sequences[0].steps[0].trigger == "按下骨头"


def test_static_function_and_features_have_separate_evidence():
    payload = semantic_extraction()
    payload["action_sequences"] = []
    payload["functions"] = [{
        "fact": "底座可放置名片",
        "evidence": [{
            "image_index": 0, "bbox": [.1, .5, .7, .8], "kind": "printed",
            "text": "名片收纳槽", "confidence": .9,
        }],
    }]
    facts = ProductExtraction.model_validate(payload)
    draft = build_draft(facts)
    assert facts.function == "底座可放置名片"
    assert "特点细节：底座包含骨头造型按键" in draft.form_data["attributes"]
    assert "功能：底座可放置名片" in draft.form_data["attributes"]
    assert draft.form_data["_processing_extraction"]["functions"][0]["evidence"][0]["text"] == "名片收纳槽"


def test_repeated_action_functions_do_not_reorder_or_duplicate_action_summary():
    payload = semantic_extraction()
    payload["functions"] = [{
        "fact": "按下骨头就能转动前爪",
        "evidence": payload["action_sequences"][0]["steps"][0]["evidence"],
    }]
    facts = ProductExtraction.model_validate(payload)
    assert facts.function == "按压前方骨头造型按键；前爪随之转动；松手后复位"
    assert "按下骨头就能转动前爪" not in facts.function


def test_uncertain_action_sequence_cannot_partially_claim_return_mechanism():
    payload = semantic_extraction()
    payload["action_sequences"][0]["steps"][-1]["evidence"][0]["confidence"] = .4
    payload["features"][0]["evidence"][0]["confidence"] = .5
    facts = ProductExtraction.model_validate(payload)
    assert facts.function == ""
    assert {issue.field for issue in facts.review_issues} == {"features", "actions"}
    assert "底座包含骨头造型按键" not in build_draft(facts).form_data["attributes"]


def test_missing_title_and_dimensions_stay_pending_instead_of_being_invented():
    payload = semantic_extraction()
    payload.update(title_block=None, product_name="模型推测的名字", dimension_evidence="")
    facts = ProductExtraction.model_validate(payload)
    draft = build_draft(facts)
    assert facts.product_name == ""
    assert facts.dimensions_mm == (None, None, None)
    assert draft.title.value in (None, "")
    assert draft.main_image_title.value in (None, "")
    assert draft.form_data["_processing_extraction"]["review_issues"][0]["field"] == "title"


def test_one_refinement_pass_preserves_unrequested_fields_and_original_indices():
    with TemporaryDirectory() as directory:
        image = Path(directory) / "poster.jpg"
        Image.new("RGB", (1000, 6000), "white").save(image)
        first = semantic_extraction()
        first["title_block"] = None
        first["refinement_requests"] = [{
            "field": "title", "image_index": 0, "bbox": [.1, .1, .9, .2], "reason": "标题小字不清",
        }]
        refined = semantic_extraction()
        refined["dimensions_mm"] = [999, 999, 999]
        refined["features"] = []
        messages = []
        with patch("app.product_processing.vision_request_slot"), patch(
            "app.product_processing.http_json",
            side_effect=[{"output_text": json.dumps(first)}, {"output_text": json.dumps(refined)}],
        ) as request, patch("app.product_processing.verify_printed_title", return_value={"status": "matched"}):
            result = extract_product([image], CONFIG, progress=messages.append)
        assert request.call_count == 2
        facts = result["facts"]
        assert facts["product_name"] == "小狗护食员"
        assert facts["dimensions_mm"] == [75, 62, 65]
        assert len(facts["features"]) == 1
        assert not facts["review_issues"]
        assert not facts["refinement_requests"]
        assert len(result["diagnostics"]["requests"]) == 2
        assert "局部精读" in messages[0]
        content = request.call_args.kwargs["payload"]["input"][0]["content"]
        assert len([item for item in content if item["type"] == "input_image"]) == 2
        texts = [item["text"] for item in content if item["type"] == "input_text"]
        assert any("width=1000px, height=6000px" in text for text in texts)
        assert any("CROP REFINEMENT PASS" in text and "ORIGINAL image_index" in text for text in texts)
        assert any(text.startswith("Crop mapping:") and '"image_index":0' in text for text in texts)


def test_refinement_outage_keeps_first_pass_as_pending_and_does_not_retry():
    with TemporaryDirectory() as directory:
        image = Path(directory) / "poster.jpg"
        Image.new("RGB", (100, 100), "white").save(image)
        first = semantic_extraction()
        first["refinement_requests"] = [{
            "field": "dimensions", "image_index": 0, "bbox": [.1, .1, .9, .5], "reason": "尺寸不清",
        }]
        with patch("app.product_processing.vision_request_slot"), patch(
            "app.product_processing.http_json",
            side_effect=[{"output_text": json.dumps(first)}, HttpRequestError("bad gateway", status_code=502)],
        ) as request:
            result = extract_product([image], CONFIG)
        assert request.call_count == 2
        assert result["facts"]["dimensions_mm"] == [75, 62, 65]
        assert any("局部精读未完成" in item["reason"] for item in result["facts"]["review_issues"])


def test_cancel_before_refinement_never_starts_second_request():
    with TemporaryDirectory() as directory:
        image = Path(directory) / "poster.jpg"
        Image.new("RGB", (100, 100), "white").save(image)
        first = semantic_extraction()
        first["refinement_requests"] = [{
            "field": "title", "image_index": 0, "bbox": [.1, .1, .9, .5], "reason": "小字不清",
        }]
        cancelled = False

        def progress(_message):
            nonlocal cancelled
            cancelled = True

        with patch("app.product_processing.vision_request_slot"), patch(
            "app.product_processing.http_json", return_value={"output_text": json.dumps(first)},
        ) as request, pytest.raises(ImageGenerationCancelled):
            extract_product([image], CONFIG, progress=progress, cancel_check=lambda: cancelled)
        assert request.call_count == 1


def test_multi_image_action_sources_are_all_required_for_generation():
    with TemporaryDirectory() as directory:
        root = Path(directory)
        originals = [root / "first.jpg", root / "second.jpg"]
        for path in originals:
            Image.new("RGB", (500, 500), "white").save(path)
        facts = semantic_extraction()
        second = copy.deepcopy(facts["action_sequences"][0])
        second["image_index"] = 1
        for step in second["steps"]:
            step["evidence"][0]["image_index"] = 1
        facts["action_sequences"].append(second)

        def generate(_config, _prompt, output, _reference, **kwargs):
            Image.new("RGB", (480, 480), "white").save(output)
            return {"ok": True}

        with patch("app.product_processing.extract_product", return_value={"facts": facts}), patch(
            "app.product_processing.generate_product_main_image", side_effect=generate,
        ):
            draft = prepare_product(originals, root / "prepared", {})
        evidence = draft.form_data["_processing_action_reference"]
        assert len(evidence["sources"]) == 2
        context = context_from_product(draft, root / "out", template_key="douyin-miaoshou-v1")
        assert context.action_reference_images == [Path(evidence["path"])]
        draft.assets = [asset for asset in draft.assets if asset.path != str(originals[1].resolve())]
        context = context_from_product(draft, root / "out", template_key="douyin-miaoshou-v1")
        assert not context.action_reference_images
