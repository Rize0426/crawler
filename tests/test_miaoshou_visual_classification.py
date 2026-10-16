"""妙手精简分类、文件名优先规则及视觉请求体回归。"""

from __future__ import annotations

import base64
import json
import tempfile
import unittest
from contextlib import nullcontext
from io import BytesIO
from pathlib import Path
from unittest.mock import patch

from PIL import Image

from app.importers import vision


API_CONFIG = {"AIHUB_IMAGE_BASE_URL": "https://images.example/v1", "AIHUB_IMAGE_API_KEY": "test-key"}


class MiaoshouVisualClassificationTests(unittest.TestCase):
    @staticmethod
    def make_images(root: Path, names: list[str]) -> list[Path]:
        paths = [root / name for name in names]
        for path in paths:
            Image.new("RGB", (1600, 1200), "white").save(path)
        return paths

    def test_unique_chinese_main_filename_skips_api_and_image_encoding(self):
        with tempfile.TemporaryDirectory() as directory:
            paths = self.make_images(Path(directory), ["细节.png", "收纳盒_主图_01.png", "尺寸图.png"])
            original_bytes = [path.read_bytes() for path in paths]
            with patch.object(vision, "http_json") as request, patch.object(
                vision, "_classification_image_url",
            ) as encode, patch.object(vision, "classify_images") as classify:
                result = vision.analyze_product_images(
                    paths, API_CONFIG, main_detail_only=True,
                    txt_content="产品名称：九色鹿收纳盒\n商品属性：设计灵感：壁画纹样；功能：首饰收纳",
                    sku_candidates=["SKU-1"],
                )
            self.assertEqual([path.read_bytes() for path in paths], original_bytes)
        request.assert_not_called()
        encode.assert_not_called()
        classify.assert_not_called()
        self.assertEqual(result["provider"], "filename_rules")
        self.assertEqual(result["main_image"], str(paths[1].resolve()))
        self.assertEqual(result["detail_images"], [str(paths[index].resolve()) for index in (0, 2)])
        self.assertEqual([item["role"] for item in result["images"]], ["detail", "main", "detail"])
        self.assertEqual(result["size_chart_images"], [])
        self.assertFalse(any(item["sku_labels"] for item in result["images"]))
        self.assertIsNone(result["same_subject"])
        self.assertFalse(result["images"][1]["white_background"])
        self.assertEqual(result["attempts"], [])
        self.assertEqual(result["form_data"]["product_name"], "九色鹿收纳盒")
        self.assertEqual(result["form_data"]["attributes"], "设计灵感：壁画纹样；功能：首饰收纳")

    def test_api_used_without_unique_main_and_selects_one_main(self):
        for names in (
            ["正面.png", "背面.png", "尺寸图.png"],
            ["主图A.png", "主图B.png", "尺寸图.png"],
        ):
            with self.subTest(names=names), tempfile.TemporaryDirectory() as directory:
                paths = self.make_images(Path(directory), names)
                response = {"output_text": json.dumps({
                    "same_subject": True, "main_image": 2,
                    "images": [
                        {"file": 1, "role": "main", "white_background": True, "has_visible_text": False,
                         "single_product_subject": True, "confidence": 0.95},
                        {"file": 2, "white_background": True, "has_visible_text": False,
                         "single_product_subject": True, "confidence": 0.98},
                        {"file": 3, "role": "spec_1_image", "sku_labels": ["SKU-SECRET"],
                         "dimension_evidence_text": "12 cm", "confidence": 0.96},
                    ],
                    "form_data": {"product_name": "模型改写标题"},
                })}
                with patch.object(vision, "http_json", return_value=response) as request, patch.object(
                    vision, "vision_request_slot", return_value=nullcontext(),
                ):
                    result = vision.analyze_product_images(
                        paths, API_CONFIG, main_detail_only=True,
                        txt_content="产品名称：SOURCE-TITLE", sku_candidates=["SKU-SECRET"],
                    )
                request.assert_called_once()
                self.assertEqual(result["main_image"], str(paths[1].resolve()))
                self.assertEqual([item["role"] for item in result["images"]], ["detail", "main", "detail"])
                self.assertEqual(result["size_chart_images"], [])
                self.assertFalse(result["images"][2]["is_dimension_image"])
                self.assertEqual(result["images"][2]["sku_labels"], [])
                self.assertEqual(result["confidence"], 0.95)
                self.assertFalse(result["requires_review"])
                self.assertEqual(result["form_data"]["product_name"], "SOURCE-TITLE")
                content = request.call_args.kwargs["payload"]["input"][0]["content"]
                prompt = content[0]["text"]
                for omitted in ("SOURCE-TITLE", "SKU-SECRET", "dimension_evidence", "form_data", "size_chart_images"):
                    self.assertNotIn(omitted, prompt)
                self.assertLess(len(prompt), len(vision._analysis_prompt(names, "", [])))
                self.assertEqual(len(content), 4)
                self.assertTrue(all(item["detail"] == "low" for item in content[1:]))
                encoded = content[1]["image_url"]
                with Image.open(BytesIO(base64.b64decode(encoded.split(",", 1)[1]))) as thumbnail:
                    self.assertEqual(thumbnail.size, (1024, 768))
                with Image.open(paths[0]) as original:
                    self.assertEqual(original.size, (1600, 1200))

    def test_stored_internal_names_use_original_upload_names(self):
        with tempfile.TemporaryDirectory() as directory:
            paths = self.make_images(Path(directory), ["source-001.png", "source-003.png"])
            with patch.object(vision, "http_json") as request:
                result = vision.analyze_product_images(
                    paths, API_CONFIG, main_detail_only=True,
                    image_filenames=["细节.png", "九色鹿主图.png"],
                )
            request.assert_not_called()
            self.assertEqual(result["main_image"], str(paths[1].resolve()))
            self.assertEqual(result["detail_images"], [str(paths[0].resolve())])

    def test_invalid_main_and_omitted_images_remain_details_for_review(self):
        with tempfile.TemporaryDirectory() as directory:
            paths = self.make_images(Path(directory), ["01.png", "02.png", "03.png"])
            for evidence in ({}, {"white_background": True, "has_visible_text": True, "single_product_subject": True}):
                with self.subTest(evidence=evidence):
                    response = {"output_text": json.dumps({
                        "main_image": 1, "size_chart_images": [2],
                        "images": [{"file": 1, "confidence": 0.99, **evidence}],
                    })}
                    with patch.object(vision, "http_json", return_value=response), patch.object(
                        vision, "vision_request_slot", return_value=nullcontext(),
                    ):
                        result = vision.analyze_product_images(paths, API_CONFIG, main_detail_only=True)
                    self.assertIsNone(result["main_image"])
                    self.assertEqual(result["size_chart_images"], [])
                    self.assertEqual(result["detail_images"], [str(path.resolve()) for path in paths])
                    self.assertTrue(all(item["role"] == "detail" for item in result["images"]))
                    self.assertTrue(result["requires_review"])

    def test_local_and_api_failure_fallback_never_assign_spec_images(self):
        for config in ({}, {**API_CONFIG, "AIHUB_VISION_RETRIES": "0"}):
            with self.subTest(configured=bool(config)), tempfile.TemporaryDirectory() as directory:
                paths = self.make_images(Path(directory), ["main-a.png", "main-b.png", "尺寸图.png", "reference.png"])
                with patch.object(vision, "http_json", side_effect=RuntimeError("unavailable")), patch.object(
                    vision, "vision_request_slot", return_value=nullcontext(),
                ):
                    result = vision.analyze_product_images(paths, config, main_detail_only=True)
                self.assertEqual(result["provider"], "local_rules")
                self.assertEqual([item["role"] for item in result["images"]], ["main", "detail", "detail", "detail"])
                self.assertEqual(result["size_chart_images"], [])
                self.assertEqual(result["excluded_style_references"], [])
                self.assertEqual(len(result["detail_images"]), 3)
                self.assertTrue(result["requires_review"])

    def test_default_mode_preserves_spec_classification_and_original_requests(self):
        with tempfile.TemporaryDirectory() as directory:
            paths = self.make_images(Path(directory), ["商品主图.png", "尺寸图.png"])
            response = {"output_text": json.dumps({"images": [
                {"file": 1, "role": "main", "confidence": 0.95},
                {"file": 2, "role": "spec_1_image", "dimension_evidence_text": "12 cm", "confidence": 0.9},
            ]})}
            with patch.object(vision, "http_json", return_value=response) as request, patch.object(
                vision, "vision_request_slot", return_value=nullcontext(),
            ):
                result = vision.analyze_product_images(paths, {
                    **API_CONFIG, "AIHUB_MIAOSHOU_VISION_DETAIL": "low", "AIHUB_MIAOSHOU_VISION_MAX_EDGE": "512",
                })
            self.assertEqual(result["size_chart_images"], [str(paths[1].resolve())])
            image_input = request.call_args.kwargs["payload"]["input"][0]["content"][1]
            self.assertEqual(image_input["detail"], "high")
            self.assertEqual(base64.b64decode(image_input["image_url"].split(",", 1)[1]), paths[0].read_bytes())

    def test_thumbnail_preserves_transparency_orientation_and_small_image_size(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            transparent = root / "transparent.png"
            Image.new("RGBA", (80, 40), (255, 0, 0, 0)).save(transparent)
            url = vision._classification_image_url(transparent, 512)
            with Image.open(BytesIO(base64.b64decode(url.split(",", 1)[1]))) as image:
                self.assertEqual(image.size, (80, 40))
                self.assertEqual(image.getpixel((20, 20)), (255, 255, 255))
            rotated = root / "rotated.jpg"
            exif = Image.Exif()
            exif[274] = 6
            Image.new("RGB", (1200, 600), "white").save(rotated, exif=exif)
            url = vision._classification_image_url(rotated, 512)
            with Image.open(BytesIO(base64.b64decode(url.split(",", 1)[1]))) as image:
                self.assertEqual(image.size, (256, 512))


if __name__ == "__main__":
    unittest.main()
