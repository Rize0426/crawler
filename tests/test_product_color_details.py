"""Palette fidelity and evidence-based detail selection; no external requests."""

import copy
import json
from pathlib import Path
from unittest.mock import patch

import pytest
from PIL import Image
from pydantic import ValidationError

from app.product_processing import ProductExtraction, build_draft, extract_product
from tests.test_product_processing import semantic_extraction


def color(name, *, basis="printed_palette", parts=None, primary=False, confidence=.95):
    return {
        "name": name, "parts": parts or [], "basis": basis, "is_dominant": primary,
        "evidence": [{
            "image_index": 0, "bbox": [.1, .8, .2, .9],
            "kind": "printed" if basis != "visual" else "visual",
            "text": name if basis != "visual" else "",
            "observation": "主体可见该色" if basis == "visual" else "",
            "confidence": confidence,
        }],
    }


def feature(text, *, key="", purpose="distinctive", kind="structure", priority=2, confidence=.95):
    return {
        "fact": text, "concise_fact": text, "detail_key": key,
        "kind": kind, "purpose": purpose, "priority": priority,
        "evidence": [{
            "image_index": 0, "bbox": [.1, .6, .4, .9],
            "kind": "printed", "text": text, "confidence": confidence,
        }],
    }


def test_printed_palette_preserves_shades_and_never_adds_visual_aliases():
    payload = semantic_extraction()
    payload["colors"] = [
        color("橘黄", parts=["制服", "帽子"]),
        color("奶油白", parts=["包裹"]),
        color("炭黑", parts=["头发"]),
        color("霁蓝", parts=["底座", "笔"], primary=True),
        color("蓝色", basis="visual", parts=["底座"], primary=True),
        color("灰色", basis="visual", parts=["阴影"]),
    ]
    payload["component_colors"] = ["蓝色底座", "橙色服装", "白色", "黑色", "灰色"]
    payload["dominant_color"] = "蓝色"
    facts = ProductExtraction.model_validate(payload)
    assert facts.component_colors == ["橘黄", "奶油白", "炭黑", "霁蓝"]
    assert facts.dominant_color == "霁蓝"
    draft = build_draft(facts)
    assert draft.component_colors == facts.component_colors
    assert draft.skus[0].spec_1.value == "橘黄"
    assert facts.colors[3].parts == ["底座", "笔"]
    assert len(facts.colors) == 6  # Audit retains excluded observations.


@pytest.mark.parametrize("name,quote", [
    ("蓝", "蓝灰"), ("蓝色", "霁蓝"), ("白色", "奶油白"), ("橙色", "橘黄"),
    ("蓝色底座", "霁蓝（底座/笔）"),
])
def test_generic_or_invented_name_cannot_replace_printed_label(name, quote):
    payload = semantic_extraction()
    candidate = color(name)
    candidate["evidence"][0]["text"] = quote
    payload["colors"] = [candidate]
    with pytest.raises(ValidationError, match="complete source label"):
        ProductExtraction.model_validate(payload)


def test_palette_labels_allow_usage_annotation_and_low_confidence_stays_pending():
    payload = semantic_extraction()
    palette_color = color("霁蓝", primary=True)
    palette_color["evidence"][0]["text"] = "霁蓝（底座/笔）"
    payload["colors"] = [palette_color, color("奶油白", confidence=.5), color("白色", basis="visual")]
    facts = ProductExtraction.model_validate(payload)
    assert facts.component_colors == ["霁蓝"]
    assert any(issue.field == "colors" and "奶油白" in issue.reason for issue in facts.review_issues)


def test_without_palette_visual_names_remain_conservative_and_duplicates_collapse():
    payload = semantic_extraction()
    payload["colors"] = [
        color("浅蓝色", basis="visual", primary=True, parts=["底座"]),
        color("浅蓝色", basis="visual", parts=["帽子"]),
        color("米白色", basis="visual", parts=["台面"]),
    ]
    facts = ProductExtraction.model_validate(payload)
    assert facts.component_colors == ["浅蓝色", "米白色"]
    assert facts.dominant_color == "浅蓝色"
    assert not any(item.basis == "printed_palette" for item in facts.colors)


def test_detail_selection_prioritizes_atomic_structure_and_audits_exclusions():
    payload = semantic_extraction()
    payload["features"] = [
        feature("正面、侧面、背面及底部多角度展示", purpose="presentation"),
        feature("蓝色和米白色组成", purpose="color"),
        feature("快递员与包裹组合造型", purpose="identity"),
        feature("按压后笔尖缩回", purpose="action"),
        feature("底部盖板可拆卸", key="removable-cover", priority=1),
        feature("可拆底盖", key="REMOVABLE-COVER", priority=2),
        feature("笔滑块与包裹组件相连", key="slider", priority=1),
        feature("表面有竖向分格", key="grooves", kind="detail"),
        feature("包裹正面有封带图案", key="parcel-tape", kind="detail"),
        feature("帽子有细小装饰", key="hat", kind="appearance", priority=3),
    ]
    facts = ProductExtraction.model_validate(payload)
    selected = facts.selected_feature_copy()
    assert selected == ["底部盖板可拆卸", "笔滑块与包裹组件相连", "表面有竖向分格", "包裹正面有封带图案"]
    assert len(facts.features) == 10
    reasons = {item.candidate_index: item.reason for item in facts.feature_selection}
    assert "重复" in reasons[5]
    assert "版面" in reasons[0]
    assert "4条" in reasons[9]
    attributes = build_draft(facts).form_data["attributes"]
    assert "多角度" not in attributes
    assert "可拆底盖" not in attributes
    assert "底部盖板可拆卸" in attributes
    assert ProductExtraction.model_validate(facts.model_dump()).selected_feature_copy() == selected


def test_does_not_pad_missing_details_or_drop_distinct_material_facts():
    payload = semantic_extraction()
    payload["features"] = [
        feature("明确标注采用PLA", key="material", kind="material", priority=1),
        feature("漂亮精致", purpose="general"),
        feature("底部盖板可拆", confidence=.4),
    ]
    facts = ProductExtraction.model_validate(payload)
    assert facts.selected_feature_copy() == ["明确标注采用PLA"]


def test_legacy_semantic_cache_remains_readable_without_new_evidence():
    payload = semantic_extraction()
    payload["extraction_profile"] = "semantic-evidence-v3"
    payload.pop("colors")
    facts = ProductExtraction.model_validate(payload)
    assert facts.component_colors == payload["component_colors"]
    assert facts.product_name == payload["product_name"]
    assert "底座包含骨头造型按键" in build_draft(facts).form_data["attributes"]


def test_color_refinement_does_not_change_other_fields_and_validates_image_indices(tmp_path: Path):
    image = tmp_path / "poster.jpg"
    Image.new("RGB", (1000, 1500), "white").save(image)
    first = semantic_extraction()
    first["refinement_requests"] = [{
        "field": "colors", "image_index": 0, "bbox": [.1, .8, .8, .98], "reason": "配色名称小字不清",
    }]
    refined = copy.deepcopy(first)
    refined["colors"] = [color("霁蓝", primary=True)]
    refined["dimensions_mm"] = [999, 999, 999]
    with patch("app.product_processing.vision_request_slot"), patch(
        "app.product_processing.http_json", side_effect=[
            {"output_text": json.dumps(first)}, {"output_text": json.dumps(refined)},
        ],
    ) as request:
        result = extract_product([image], {"AIHUB_IMAGE_BASE_URL": "https://test.invalid/v1", "AIHUB_IMAGE_API_KEY": "test"})
    assert request.call_count == 2
    assert result["facts"]["component_colors"] == ["霁蓝"]
    assert result["facts"]["dimensions_mm"] == [75, 62, 65]
    refined["colors"][0]["evidence"][0]["image_index"] = 1
    with patch("app.product_processing.vision_request_slot"), patch(
        "app.product_processing.http_json", return_value={"output_text": json.dumps(refined)},
    ), pytest.raises(ValueError, match="PRODUCT_EXTRACTION_FAILED"):
        extract_product([image], {"AIHUB_IMAGE_BASE_URL": "https://test.invalid/v1", "AIHUB_IMAGE_API_KEY": "test"})
