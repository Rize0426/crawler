"""验证批次本地分类与单图视觉 API 的边界和字段契约。"""

from __future__ import annotations

import tempfile
import unittest
import json
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import patch

from PIL import Image

import app.importers.vision as vision_module
from app.importers.vision import analyze_product_images, describe_single_product_image
from app.vision.local_classifier import classify_image


class LocalClassifierTests(unittest.TestCase):
    """验证图片角色分类、语言路由及视觉模型回退。"""

    def test_text_fallback_ignores_asset_guide_numbered_lines(self) -> None:
        """视觉文本兜底只读取 Listing 五点，不能把资产指南图片编号当卖点。"""
        text = """Amazon listing asset guide
Image order suggestion:
1. amazon_01_main_white.png - pure white background.
2. amazon_06_features.png - feature overview.

五点描述 / Key bullets:
1. 兔耳可拆结构。
2. 抽屉式收纳。
"""
        values = vision_module._form_data_from_text(text)
        self.assertEqual(values["selling_points"], ["兔耳可拆结构。", "抽屉式收纳。"])

    def test_dimension_image_comes_from_local_rules(self) -> None:
        """本地尺寸词筛选应独占尺寸图分组，并在内部映射为规格 1 图片。"""

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "商品尺寸图.png"
            Image.new("RGB", (320, 240), "white").save(path)
            result = analyze_product_images([path], {"AIHUB_API_KEY": "must-not-be-read"})
        self.assertEqual(result["provider"], "local_rules")
        self.assertIsNone(result["main_image"])
        self.assertEqual(result["size_chart_images"], [str(path.resolve())])
        self.assertNotIn(str(path.resolve()), result["detail_images"])
        self.assertEqual(result["images"][0]["role"], "spec_1_image")
        self.assertEqual(result["images"][0]["category"], "spec_1_image")
        self.assertTrue(result["images"][0]["is_dimension_image"])

    def test_local_dimension_rules_reject_marketing_size_and_keep_measurements(self) -> None:
        """本地文件名规则不把“大尺寸”营销词当尺寸图，并保留明确尺寸证据。"""

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            paths = [
                root / "大尺寸浮雕细节.jpg",
                root / "大尺寸图案细节.jpg",
                root / "大尺寸图片展示.jpg",
                root / "200x300.jpg",
                root / "规格图-材质说明.jpg",
                root / "商品尺寸图.png",
                root / "产品-211.4mm-x-89.1mm.jpg",
                root / "产品211.4毫米尺寸.jpg",
            ]
            for path in paths:
                Image.new("RGB", (320, 240), "gray").save(path)
            images = [classify_image(path) for path in paths]

        self.assertEqual(images[0]["role"], "detail")
        self.assertFalse(images[0]["is_dimension_image"])
        self.assertEqual(images[1]["role"], "detail")
        self.assertFalse(images[1]["is_dimension_image"])
        self.assertEqual(images[2]["role"], "other")
        self.assertFalse(images[2]["is_dimension_image"])
        self.assertEqual(images[3]["role"], "other")
        self.assertFalse(images[3]["is_dimension_image"])
        self.assertEqual(images[4]["role"], "other")
        self.assertFalse(images[4]["is_dimension_image"])
        self.assertEqual(
            [item["role"] for item in images[5:]],
            ["spec_1_image", "spec_1_image", "spec_1_image"],
        )
        self.assertTrue(all(item["is_dimension_image"] for item in images[5:]))

    def test_local_main_role_uses_explicit_filename_not_white_pixels(self) -> None:
        """本地降级仅从明确主图文件名产生 main，白底像素只保留为审计信号。"""

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            white_detail = root / "white-background-detail.jpg"
            explicit_main = root / "商品主图.jpg"
            Image.new("RGB", (320, 240), "white").save(white_detail)
            Image.new("RGB", (320, 240), "gray").save(explicit_main)
            detail_result = classify_image(white_detail)
            main_result = classify_image(explicit_main)

        self.assertEqual(detail_result["role"], "detail")
        self.assertTrue(detail_result["signals"]["white_background_hint"])
        self.assertFalse(detail_result["signals"]["filename_main_role_hint"])
        self.assertEqual(main_result["role"], "main")
        self.assertTrue(main_result["signals"]["filename_main_role_hint"])

    def test_local_classifier_matches_only_filename_sku_candidates(self) -> None:
        """本地分类只从文件名命中候选 SKU，未知编码保持空标签。"""

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            matched = root / "尺寸图_SKU-001-RED.png"
            unknown = root / "尺寸图_UNKNOWN.png"
            Image.new("RGB", (320, 240), "white").save(matched)
            Image.new("RGB", (320, 240), "white").save(unknown)
            result = analyze_product_images(
                [matched, unknown], {},
                sku_candidates=["SKU-001", "SKU-001-RED", "SKU-001-BLUE"],
            )

        self.assertEqual(result["images"][0]["sku_labels"], ["SKU-001-RED"])
        self.assertEqual(result["images"][1]["sku_labels"], [])

    def test_single_image_description_uses_chinese_route(self) -> None:
        """单图视觉描述使用图片 API，并按中文路由返回淘宝检索字段。"""
        response = {
            "output_text": json.dumps({
                "product_title_zh": "白色保温旅行杯",
                "search_keyword_zh": "白色保温旅行杯",
                "product_description_zh": "白色带盖保温旅行杯",
                "exact_search_queries_zh": ["白色保温旅行杯"],
                "reference_search_queries_zh": ["保温水杯"],
                "must_have_terms_zh": ["保温", "旅行杯"],
                "hard_exclusions_zh": ["儿童奶瓶"],
            }, ensure_ascii=False),
        }
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "main.jpg"
            Image.new("RGB", (320, 240), "white").save(path)
            with patch.object(vision_module, "http_json", return_value=response) as request, patch.object(
                vision_module, "vision_request_slot", return_value=nullcontext()
            ):
                result = describe_single_product_image(
                    path,
                    {"AIHUB_IMAGE_BASE_URL": "https://images.example/v1", "AIHUB_IMAGE_API_KEY": "image-key"},
                    "zh-CN",
                )
        self.assertEqual(result["provider"], "image_api")
        self.assertEqual(result["image_text_language"], "zh-CN")
        self.assertEqual(result["product_title_zh"], "白色保温旅行杯")
        payload = request.call_args.kwargs["payload"]
        self.assertEqual(payload["model"], "gpt-5.6-sol")
        prompt = payload["input"][0]["content"][0]["text"]
        self.assertIn("product_title_zh", prompt)
        self.assertIn("主体品类", prompt)
        self.assertIn("清楚可见", prompt)
        self.assertIn("中性品类", prompt)
        self.assertNotIn("炮台", prompt)
        self.assertNotIn("机械昆虫", prompt)

    def test_single_image_description_falls_back_to_gpt_5_5(self) -> None:
        """主视觉模型失败后严格按配置顺序尝试 gpt-5.5。"""
        response = {
            "output_text": json.dumps({
                "product_title_en": "Insulated travel bottle",
                "search_keyword_en": "insulated travel bottle",
                "product_description_en": "A lidded insulated travel bottle",
                "exact_search_queries_en": ["insulated travel bottle"],
                "reference_search_queries_en": ["travel water bottle"],
                "must_have_terms_en": ["insulated", "bottle"],
                "hard_exclusions_en": ["baby bottle"],
            }),
        }
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "main.jpg"
            Image.new("RGB", (320, 240), "white").save(path)
            with patch.object(vision_module, "http_json", side_effect=[RuntimeError("gpt-5.6-sol down"), response]) as request, patch.object(
                vision_module, "vision_request_slot", return_value=nullcontext()
            ):
                result = describe_single_product_image(
                    path,
                    {"AIHUB_IMAGE_BASE_URL": "https://images.example/v1", "AIHUB_IMAGE_API_KEY": "image-key"},
                )
        self.assertEqual(result["model"], "gpt-5.5")
        self.assertEqual([call.kwargs["payload"]["model"] for call in request.call_args_list], ["gpt-5.6-sol", "gpt-5.5"])

    def test_amazon_chinese_description_keeps_english_retrieval_and_user_copy(self) -> None:
        """亚马逊来源维持英文检索，同时保留用户中文标题并补全文案。"""

        response = {
            "output_text": json.dumps({
                "product_title_en": "3D Printed Rocket Desk Decor",
                "search_keyword_en": "3D printed rocket decor",
                "product_description_en": "A decorative 3D printed rocket model",
                "exact_search_queries_en": ["3D printed rocket model"],
                "reference_search_queries_en": ["rocket desk decor"],
                "must_have_terms_en": ["rocket", "3D printed"],
                "hard_exclusions_en": ["water bottle"],
                "image_title": "3D打印创意桌面摆件",
                "product_name": "太空火箭摆件",
                "product_info": "3D打印工艺制作的火箭造型桌面装饰",
            }, ensure_ascii=False),
        }
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "main.jpg"
            Image.new("RGB", (32, 32), "white").save(path)
            with patch.object(vision_module, "http_json", return_value=response) as request, patch.object(
                vision_module, "vision_request_slot", return_value=nullcontext()
            ):
                result = describe_single_product_image(
                    path,
                    {"AIHUB_IMAGE_BASE_URL": "https://images.example/v1", "AIHUB_IMAGE_API_KEY": "image-key"},
                    "zh-CN",
                    product_source="amazon",
                    product_title="自定义火箭摆件标题",
                    product_name="太空火箭",
                )
        self.assertEqual(result["source"], "amazon")
        self.assertEqual(result["image_text_language"], "zh-CN")
        self.assertEqual(result["product_title_en"], "3D Printed Rocket Desk Decor")
        self.assertEqual(result["image_title"], "自定义火箭摆件标题")
        self.assertEqual(result["product_name"], "太空火箭")
        self.assertEqual(result["product_copy_sources"]["image_title"], "user")
        prompt = request.call_args.kwargs["payload"]["input"][0]["content"][0]["text"]
        self.assertIn("image_title", prompt)
        self.assertIn("自定义火箭摆件标题", prompt)

    def test_multi_image_analysis_extracts_groups_and_form_data(self) -> None:
        """多图视觉响应应归一化图片分组、风格图排除和 TXT 表单字段。"""

        response = {
            "output_text": json.dumps({
                "main_image": 1,
                "size_chart_images": [2],
                "detail_images": [3],
                "style_reference_images": [4],
                "images": [
                    {"file": 1, "role": "main_image", "sku_labels": ["SKU-A", "INVALID"], "white_background": True, "front_view": True, "confidence": 0.98},
                    {
                        "file": 2, "role": "size_chart_images", "sku_labels": ["SKU-A", "SKU-B"],
                        "is_dimension_image": True, "dimension_evidence_type": "measurement",
                        "dimension_evidence_text": "12 cm x 8 cm", "confidence": 0.92,
                    },
                    {"file": 3, "role": "detail_images", "confidence": 0.9},
                    {"file": 4, "role": "excluded_style_references", "confidence": 0.88},
                ],
                "form_data": {"商品名称": "测试水杯", "材质": "不锈钢", "卖点": ["防漏"]},
            }, ensure_ascii=False),
        }
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            paths = [
                root / "main.jpg", root / "size.png", root / "detail.jpg", root / "style-reference.jpg",
            ]
            for path in paths:
                Image.new("RGB", (320, 240), "white").save(path)
            with patch.object(vision_module, "http_json", return_value=response) as request, patch.object(
                vision_module, "vision_request_slot", return_value=nullcontext()
            ):
                result = analyze_product_images(
                    paths,
                    {"AIHUB_IMAGE_BASE_URL": "https://images.example/v1", "AIHUB_IMAGE_API_KEY": "image-key"},
                    txt_content="商品名称：TXT 商品\n材质：塑料\n",
                    sku_candidates=["SKU-A", "SKU-B"],
                )
        self.assertEqual(result["provider"], "image_api")
        self.assertEqual(Path(result["main_image"]).name, "main.jpg")
        self.assertEqual([Path(item).name for item in result["size_chart_images"]], ["size.png"])
        self.assertEqual([Path(item).name for item in result["detail_images"]], ["detail.jpg"])
        self.assertEqual([Path(item).name for item in result["style_reference_images"]], ["style-reference.jpg"])
        self.assertEqual(result["images"][0]["sku_labels"], ["SKU-A"])
        self.assertEqual(result["images"][1]["sku_labels"], ["SKU-A", "SKU-B"])
        self.assertEqual(result["images"][1]["role"], "spec_1_image")
        self.assertEqual(result["images"][1]["category"], "spec_1_image")
        self.assertEqual(result["form_data"]["product_name"], "测试水杯")
        self.assertEqual(result["form_data"]["material"], "不锈钢")
        self.assertEqual(result["form_data"]["selling_points"], ["防漏"])
        payload = request.call_args.kwargs["payload"]
        self.assertEqual(payload["model"], "gpt-5.6-sol")
        self.assertEqual(len(payload["input"][0]["content"]), 5)
        prompt = payload["input"][0]["content"][0]["text"]
        self.assertIn(
            "图片角色必须从 main_image、size_chart_images、detail_images、excluded_style_references 中选择",
            prompt,
        )
        self.assertIn("具体数值与明确测量单位", prompt)
        self.assertIn("测量标尺、尺寸标注线和尺码参数表", prompt)
        self.assertIn("也必须能看见数值与 mm/cm/in/inch/毫米/厘米/英寸等单位", prompt)
        self.assertIn("单独出现“大尺寸”“大号”“large size”“Size”“浮雕细节”等营销描述", prompt)
        self.assertIn("禁止归入 size_chart_images", prompt)
        self.assertIn("dimension_evidence_type", prompt)
        self.assertIn("dimension_evidence_text", prompt)
        self.assertIn("逐字抄录图片中可见的尺寸证据", prompt)
        self.assertIn("纯白背景、无任何可见文字/水印/图标/尺寸线", prompt)
        self.assertIn("不要求文件名含 main 或主图", prompt)
        self.assertIn("source-004.jpg", prompt)
        self.assertIn("has_visible_text", prompt)
        self.assertIn("single_product_subject", prompt)
        self.assertIn('SKU 候选（只能原样返回）：["SKU-A", "SKU-B"]', prompt)
        self.assertIn("sku_labels", prompt)

    def test_multi_image_analysis_requires_auditable_dimension_evidence(self) -> None:
        """缺证据或仅有营销描述的尺寸角色应降级，真实 mm 证据应保留。"""

        response = {
            "output_text": json.dumps({
                "main_image": 1,
                "size_chart_images": [2, 3, 4],
                "images": [
                    {
                        "file": 1, "role": "main_image", "white_background": True,
                        "front_view": True, "confidence": 0.98,
                    },
                    {
                        "file": 2, "role": "size_chart_images", "confidence": 0.9,
                    },
                    {
                        "file": 3, "role": "size_chart_images", "is_dimension_image": True,
                        "dimension_evidence_type": "measurement",
                        "dimension_evidence_text": "大尺寸浮雕细节 / large size", "confidence": 0.9,
                    },
                    {
                        "file": 4, "role": "size_chart_images", "is_dimension_image": True,
                        "dimension_evidence_type": "measurement",
                        "dimension_evidence_text": "211.4 mm x 89.1 mm x 11.4 mm", "confidence": 0.9,
                    },
                ],
            }, ensure_ascii=False),
        }
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            paths = [
                root / "main.jpg", root / "missing-evidence.jpg",
                root / "大尺寸浮雕细节.jpg", root / "real-size.jpg",
            ]
            for path in paths:
                Image.new("RGB", (320, 240), "white").save(path)
            with patch.object(vision_module, "http_json", return_value=response), patch.object(
                vision_module, "vision_request_slot", return_value=nullcontext()
            ):
                result = analyze_product_images(
                    paths,
                    {"AIHUB_IMAGE_BASE_URL": "https://images.example/v1", "AIHUB_IMAGE_API_KEY": "image-key"},
                )

        self.assertEqual([Path(item).name for item in result["size_chart_images"]], ["real-size.jpg"])
        self.assertEqual(
            [Path(item).name for item in result["detail_images"]],
            ["missing-evidence.jpg", "大尺寸浮雕细节.jpg"],
        )
        self.assertEqual(
            [item["role"] for item in result["images"][1:]],
            ["detail", "detail", "spec_1_image"],
        )
        self.assertEqual(result["images"][3]["dimension_evidence_text"], "211.4 mm x 89.1 mm x 11.4 mm")
        self.assertEqual(sum("可审计原文证据" in warning for warning in result["warnings"]), 2)
        self.assertTrue(result["requires_review"])

    def test_multi_image_analysis_accepts_main_role_without_white_background_flag(self) -> None:
        """主图只认 role=main，白底元数据不得否定明确主图角色。"""

        response = {
            "output_text": json.dumps({
                "images": [
                    {
                        "file": 1, "role": "main_image", "white_background": False,
                        "front_view": True, "confidence": 0.98,
                    },
                    {"file": 2, "role": "detail_images", "confidence": 0.9},
                ],
            }),
        }
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            paths = [root / "explicit-main.jpg", root / "detail.jpg"]
            for path in paths:
                Image.new("RGB", (320, 240), "gray").save(path)
            with patch.object(vision_module, "http_json", return_value=response), patch.object(
                vision_module, "vision_request_slot", return_value=nullcontext()
            ):
                result = analyze_product_images(
                    paths,
                    {"AIHUB_IMAGE_BASE_URL": "https://images.example/v1", "AIHUB_IMAGE_API_KEY": "image-key"},
                )

        self.assertEqual(Path(result["main_image"]).name, "explicit-main.jpg")
        self.assertFalse(result["images"][0]["white_background"])
        self.assertFalse(result["images"][0].get("fallback_main", False))
        self.assertFalse(any("未检测到明确 role=main" in warning for warning in result["warnings"]))

    def test_multi_image_analysis_does_not_promote_detail_when_main_role_is_missing(self) -> None:
        """缺少 role=main 时主图保持为空，白底或正视详情图不得顶替。"""

        response = {
            "output_text": json.dumps({
                "main_image": None,
                "detail_images": [1, 2],
                "images": [
                    {
                        "file": 1, "role": "detail_images", "white_background": True,
                        "front_view": True, "confidence": 0.98,
                    },
                    {"file": 2, "role": "detail_images", "confidence": 0.9},
                ],
            }),
        }
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            paths = [root / "white-detail.jpg", root / "detail.jpg"]
            for path in paths:
                Image.new("RGB", (320, 240), "white").save(path)
            with patch.object(vision_module, "http_json", return_value=response), patch.object(
                vision_module, "vision_request_slot", return_value=nullcontext()
            ):
                result = analyze_product_images(
                    paths,
                    {"AIHUB_IMAGE_BASE_URL": "https://images.example/v1", "AIHUB_IMAGE_API_KEY": "image-key"},
                )

        self.assertIsNone(result["main_image"])
        self.assertEqual([Path(item).name for item in result["detail_images"]], ["white-detail.jpg", "detail.jpg"])
        self.assertTrue(any("未检测到明确 role=main" in warning for warning in result["warnings"]))
        self.assertTrue(result["requires_review"])

    def test_multi_image_analysis_does_not_alias_white_background_role_to_main(self) -> None:
        """模型返回 white_background 角色时不得绕过 role=main 合同。"""

        response = {
            "output_text": json.dumps({
                "images": [
                    {
                        "file": 1, "role": "white_background", "white_background": True,
                        "front_view": True, "confidence": 0.98,
                    },
                ],
            }),
        }
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "white-detail.jpg"
            Image.new("RGB", (320, 240), "white").save(path)
            with patch.object(vision_module, "http_json", return_value=response), patch.object(
                vision_module, "vision_request_slot", return_value=nullcontext()
            ):
                result = analyze_product_images(
                    [path],
                    {"AIHUB_IMAGE_BASE_URL": "https://images.example/v1", "AIHUB_IMAGE_API_KEY": "image-key"},
                )

        self.assertIsNone(result["main_image"])
        self.assertEqual(result["images"][0]["role"], "other")
        self.assertEqual(result["detail_images"], [str(path.resolve())])

    def test_visual_evidence_promotes_only_clean_white_product_to_main_role(self) -> None:
        """视觉分类可写入 main，但带字白底详情图不能参与主图竞争。"""

        response = {
            "output_text": json.dumps({
                "images": [
                    {
                        "file": 1, "role": "detail_images", "white_background": True,
                        "has_visible_text": True, "single_product_subject": True,
                        "front_view": True, "confidence": 0.98,
                    },
                    {
                        "file": 2, "role": "detail_images", "white_background": True,
                        "has_visible_text": False, "single_product_subject": True,
                        "front_view": True, "confidence": 0.96,
                    },
                ],
            }),
        }
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            paths = [root / "source-003.jpg", root / "source-004.jpg"]
            for path in paths:
                Image.new("RGB", (320, 240), "white").save(path)
            with patch.object(vision_module, "http_json", return_value=response), patch.object(
                vision_module, "vision_request_slot", return_value=nullcontext()
            ):
                result = analyze_product_images(
                    paths,
                    {"AIHUB_IMAGE_BASE_URL": "https://images.example/v1", "AIHUB_IMAGE_API_KEY": "image-key"},
                )

        self.assertEqual(Path(result["main_image"]).name, "source-004.jpg")
        self.assertEqual(result["images"][1]["role"], "main")
        self.assertEqual(
            result["images"][1]["visual_main_evidence"],
            "white_background_no_text_single_product",
        )
        self.assertEqual([Path(item).name for item in result["detail_images"]], ["source-003.jpg"])
        self.assertTrue(any("已归一化为 role=main" in warning for warning in result["warnings"]))

    def test_top_level_main_candidate_with_visible_text_is_rejected(self) -> None:
        """顶层 main 候选不能覆盖明细中的带字证据。"""

        response = {
            "output_text": json.dumps({
                "main_image": 1,
                "detail_images": [2],
                "images": [
                    {
                        "file": 1, "role": "detail_images", "white_background": True,
                        "has_visible_text": True, "single_product_subject": True,
                        "front_view": True, "confidence": 0.98,
                    },
                    {"file": 2, "role": "detail_images", "confidence": 0.9},
                ],
            }),
        }
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            paths = [root / "source-003.jpg", root / "detail.jpg"]
            for path in paths:
                Image.new("RGB", (320, 240), "white").save(path)
            with patch.object(vision_module, "http_json", return_value=response), patch.object(
                vision_module, "vision_request_slot", return_value=nullcontext()
            ):
                result = analyze_product_images(
                    paths,
                    {"AIHUB_IMAGE_BASE_URL": "https://images.example/v1", "AIHUB_IMAGE_API_KEY": "image-key"},
                )

        self.assertIsNone(result["main_image"])
        self.assertEqual([Path(item).name for item in result["detail_images"]], ["source-003.jpg", "detail.jpg"])
        self.assertTrue(any("存在文字或多主体" in warning for warning in result["warnings"]))

    def test_visual_main_evidence_requires_boolean_white_background(self) -> None:
        """字符串 white_background 值不得被 Python 真值规则误升为主图。"""

        response = {
            "output_text": json.dumps({
                "images": [{
                    "file": 1, "role": "detail_images", "white_background": "false",
                    "has_visible_text": False, "single_product_subject": True,
                    "confidence": 0.95,
                }],
            }),
        }
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "source-003.jpg"
            Image.new("RGB", (320, 240), "white").save(path)
            with patch.object(vision_module, "http_json", return_value=response), patch.object(
                vision_module, "vision_request_slot", return_value=nullcontext()
            ):
                result = analyze_product_images(
                    [path],
                    {"AIHUB_IMAGE_BASE_URL": "https://images.example/v1", "AIHUB_IMAGE_API_KEY": "image-key"},
                )

        self.assertIsNone(result["main_image"])
        self.assertFalse(result["images"][0]["white_background"])
        self.assertEqual(result["images"][0]["role"], "detail")

    def test_multi_image_analysis_falls_back_to_local_roles(self) -> None:
        """主备视觉请求失败时应保留 TXT 字段并排除文件名标记的风格图。"""

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            product = root / "暗色商品.jpg"
            style = root / "style-reference.jpg"
            size = root / "商品尺寸图.png"
            Image.new("RGB", (320, 240), "black").save(product)
            Image.new("RGB", (320, 240), "gray").save(style)
            Image.new("RGB", (320, 240), "white").save(size)
            with patch.object(vision_module, "http_json", side_effect=RuntimeError("upstream down")), patch.object(
                vision_module, "vision_request_slot", return_value=nullcontext()
            ):
                result = analyze_product_images(
                    [product, style, size],
                    {"AIHUB_IMAGE_BASE_URL": "https://images.example/v1", "AIHUB_IMAGE_API_KEY": "image-key", "AIHUB_VISION_RETRIES": "0"},
                    txt_content="商品名称：降级商品\n卖点1：防漏\n",
                )
        self.assertEqual(result["provider"], "local_rules")
        self.assertIsNone(result["main_image"])
        self.assertIn(str(product.resolve()), result["detail_images"])
        self.assertEqual([Path(item).name for item in result["size_chart_images"]], ["商品尺寸图.png"])
        self.assertEqual([Path(item).name for item in result["excluded_style_references"]], ["style-reference.jpg"])
        self.assertNotIn(str(style.resolve()), result["detail_images"])
        self.assertTrue(any("未检测到明确 role=main" in warning for warning in result["warnings"]))
        self.assertEqual(result["form_data"]["product_name"], "降级商品")
        self.assertEqual(result["form_data"]["selling_points"], ["防漏"])

    def test_catalog_analysis_sends_all_images_and_txt_to_primary_model(self) -> None:
        """目录视觉解析一次提交全部图片与 TXT，并返回表单和图片分组。"""
        response = {
            "output_text": json.dumps({
                "same_subject": True,
                "images": [
                    {"file": "main.jpg", "role": "main", "white_background": True, "front_view": True, "confidence": 0.96},
                    {
                        "file": "size.png", "role": "size_chart", "is_dimension_image": True,
                        "dimension_evidence_type": "measurement",
                        "dimension_evidence_text": "24 cm x 8 cm", "confidence": 0.94,
                    },
                    {"file": "detail.jpg", "role": "detail", "confidence": 0.9},
                    {"file": "reference.jpg", "role": "style_reference", "confidence": 0.9},
                ],
                "form_data": {
                    "product_name": "保温旅行杯",
                    "category": "水杯",
                    "material": "不锈钢",
                    "selling_points": ["密封防漏"],
                },
                "warnings": [],
            }, ensure_ascii=False),
        }
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            paths = []
            for name in ("main.jpg", "size.png", "detail.jpg", "reference.jpg"):
                path = root / name
                Image.new("RGB", (320, 240), "white").save(path)
                paths.append(path)
            with patch.object(vision_module, "http_json", return_value=response) as request, patch.object(
                vision_module, "vision_request_slot", return_value=nullcontext()
            ):
                result = analyze_product_images(
                    paths,
                    {
                        "AIHUB_IMAGE_BASE_URL": "https://images.example/v1",
                        "AIHUB_IMAGE_API_KEY": "image-key",
                        "AIHUB_VISION_PRIMARY_MODEL": "gpt-5.6-sol",
                        "AIHUB_VISION_FALLBACK_MODEL": "gpt-5.5",
                    },
                    txt_content="商品名称：保温旅行杯\n材质：不锈钢\n1. 密封防漏",
                )
        self.assertEqual(result["provider"], "image_api")
        self.assertEqual(result["main_image"], str(paths[0].resolve()))
        self.assertEqual(result["size_chart_images"], [str(paths[1].resolve())])
        self.assertEqual(result["detail_images"], [str(paths[2].resolve())])
        self.assertEqual(result["excluded_style_references"], [str(paths[3].resolve())])
        self.assertEqual(result["form_data"]["material"], "不锈钢")
        payload = request.call_args.kwargs["payload"]
        self.assertEqual(payload["model"], "gpt-5.6-sol")
        self.assertEqual(len(payload["input"][0]["content"]), 5)
        self.assertIn("商品名称：保温旅行杯", payload["input"][0]["content"][0]["text"])

    def test_catalog_analysis_retries_invalid_json_then_uses_fallback(self) -> None:
        """模型返回坏 JSON 时有限重试，最终仍返回本地可审计降级结果。"""
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "product.jpg"
            Image.new("RGB", (320, 240), "white").save(path)
            with patch.object(vision_module, "http_json", side_effect=[
                {"output_text": "not-json"},
                {"output_text": "still-not-json"},
                {"output_text": "nope"},
                {"output_text": "nope"},
            ]) as request, patch.object(vision_module, "vision_request_slot", return_value=nullcontext()):
                result = analyze_product_images(
                    [path],
                    {
                        "AIHUB_IMAGE_BASE_URL": "https://images.example/v1",
                        "AIHUB_IMAGE_API_KEY": "image-key",
                        "AIHUB_VISION_PRIMARY_MODEL": "gpt-5.6-sol",
                        "AIHUB_VISION_FALLBACK_MODEL": "gpt-5.5",
                        "AIHUB_VISION_RETRIES": "1",
                    },
                )
        self.assertEqual(result["provider"], "local_rules")
        self.assertEqual(len(request.call_args_list), 4)
        self.assertTrue(result["attempts"])
        self.assertTrue(all(item["duration_seconds"] >= 0 for item in result["attempts"]))
        self.assertTrue(any("视觉 API" in warning for warning in result["warnings"]))


if __name__ == "__main__":
    unittest.main()
