"""验证单图入口的输入约束、数据源回退和参考图筛选结果。"""

from __future__ import annotations

import inspect
import tempfile
import unittest
import json
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import patch

from PIL import Image

from app.importers import vision
from app.product_sources import (
    CollectionOperation,
    ProductCollectionResult,
    ProductSourceKind,
    TaobaoAccessBlocked,
    TaobaoCollectionStatus,
)
from app.single_image_generation import workflow


class SingleImageGenerationTests(unittest.TestCase):
    """覆盖不依赖真实网络和生图计费的工作流核心规则。"""

    def test_default_input_requires_exactly_one_image(self) -> None:
        """默认目录不能静默选择多张图片中的任意一张。"""

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with self.assertRaisesRegex(ValueError, "恰好包含 1 张"):
                workflow.resolve_input_image(str(root))
            Image.new("RGB", (16, 16), "white").save(root / "one.jpg")
            self.assertEqual(workflow.resolve_input_image(str(root)).name, "one.jpg")
            Image.new("RGB", (16, 16), "black").save(root / "two.png")
            with self.assertRaisesRegex(ValueError, "当前找到 2 张"):
                workflow.resolve_input_image(str(root))

    def test_single_image_runtime_routes_template_copy_source_and_collection_language(self) -> None:
        """单图执行入口必须显式拆分来源、模板文案语言和检索语言。"""

        source = inspect.getsource(workflow.run_single_image_generation)
        self.assertIn("image_prompt_path(language, source_kind)", source)
        self.assertIn("description[route.product_description_field]", source)
        self.assertIn("source=route.source", source)
        self.assertIn("image_text_language=language", source)
        self.assertIn("product_source=source_kind", source)

    def test_ecom_result_prevents_browser_fallback(self) -> None:
        """内网已有严格相关候选时不启动本机浏览器搜索。"""

        record = {
            "id": "B000000001",
            "title": "Insulated Travel Bottle",
            "summary": "Travel bottle for daily use",
            "designExtension": {"design_pictures": ["https://example.test/1.jpg"] * 3},
        }
        description = {
            "product_title_en": "Insulated Travel Bottle",
            "search_keyword_en": "travel bottle",
        }
        with tempfile.TemporaryDirectory() as directory:
            input_image = Path(directory) / "input.jpg"
            Image.new("RGB", (16, 16), "white").save(input_image)
            with patch.object(workflow, "fetch_es_candidates", return_value=[record]), patch.object(
                workflow, "rank_products", return_value=[workflow.normalize_product(record)]
            ), patch.object(workflow, "run_browser_collection") as browser:
                _, source, _ = workflow.collect_top_product(
                    description,
                    input_image,
                    Path(directory),
                    es_url="http://example.test/ecom_amazon",
                )
            self.assertEqual(source, "ecom_amazon")
            browser.assert_not_called()

    def test_no_ecom_result_uses_browser(self) -> None:
        """内网没有严格相关候选时必须自动回退本机浏览器。"""

        record = {
            "id": "B000000002",
            "title": "Insulated Travel Bottle",
            "summary": "Travel bottle",
            "designExtension": {"design_pictures": [
                "https://example.test/1.jpg",
                "https://example.test/2.jpg",
                "https://example.test/3.jpg",
            ]},
        }
        description = {
            "product_title_en": "Insulated Travel Bottle",
            "search_keyword_en": "travel bottle",
        }
        with tempfile.TemporaryDirectory() as directory:
            input_image = Path(directory) / "input.jpg"
            Image.new("RGB", (16, 16), "white").save(input_image)
            audit = {"returncode": 0}
            with patch.object(workflow, "fetch_es_candidates", return_value=[]), patch.object(
                workflow, "run_browser_collection", return_value=([record], audit)
            ), patch.object(
                workflow, "rank_products", return_value=[workflow.normalize_product(record)]
            ):
                _, source, audits = workflow.collect_top_product(
                    description,
                    input_image,
                    Path(directory),
                    es_url="http://example.test/ecom_amazon",
                )
            self.assertEqual(source, "local_browser")
            self.assertEqual(audits, [audit])

    def test_empty_collection_error_names_selected_store(self) -> None:
        """不同语言的数据源为空时，错误应显示实际商店名称而非旧的泛化描述。"""

        scenarios = (
            ("en", "product_title_en", "search_keyword_en", "亚马逊商店"),
            ("zh-CN", "product_title_zh", "search_keyword_zh", "淘宝商店"),
        )
        for language, title_field, query_field, expected_source_name in scenarios:
            with self.subTest(language=language), tempfile.TemporaryDirectory() as directory:
                input_image = Path(directory) / "input.jpg"
                Image.new("RGB", (16, 16), "white").save(input_image)
                description = {
                    title_field: "测试商品",
                    query_field: "测试商品检索词",
                }
                if language == "en":
                    patches = (
                        patch.object(workflow, "fetch_es_candidates", return_value=[]),
                        patch.object(workflow, "run_browser_collection", return_value=([], {"returncode": 0})),
                    )
                else:
                    empty_result = ProductCollectionResult(
                        source=ProductSourceKind.TAOBAO,
                        operation=CollectionOperation.SEARCH,
                        records=[],
                        audit={},
                    )
                    adapter = type(
                        "EmptyTaobaoAdapter",
                        (),
                        {"collect_candidates": lambda self, request: empty_result},
                    )()
                    patches = (
                        patch.object(
                            workflow,
                            "default_adapters",
                            return_value={ProductSourceKind.TAOBAO: adapter},
                        ),
                    )
                with patches[0]:
                    context = patches[1] if len(patches) > 1 else nullcontext()
                    with context:
                        with self.assertRaisesRegex(RuntimeError, expected_source_name):
                            workflow.collect_top_product(
                                description,
                                input_image,
                                Path(directory),
                                es_url="http://example.test/ecom_amazon",
                                image_text_language=language,
                            )
                self.assertTrue((Path(directory) / "collection_audits.json").is_file())

    def test_taobao_access_gate_never_reports_product_not_found(self) -> None:
        """淘宝门禁必须返回阻断异常，并在异常前保存完整采集审计。"""

        blocked_result = ProductCollectionResult(
            source=ProductSourceKind.TAOBAO,
            operation=CollectionOperation.SEARCH,
            records=[],
            audit={
                "status": TaobaoCollectionStatus.BLOCKED,
                "blocked_page_count": 1,
                "parsed_count": 0,
            },
        )
        adapter = type(
            "BlockedTaobaoAdapter",
            (),
            {"collect_candidates": lambda self, request: blocked_result},
        )()
        description = {
            "product_title_zh": "黄色深灰色多足机械造型物",
            "search_keyword_zh": "黄色深灰色多足机械造型物",
        }
        with tempfile.TemporaryDirectory() as directory:
            input_image = Path(directory) / "input.jpg"
            Image.new("RGB", (16, 16), "white").save(input_image)
            with patch.object(
                workflow, "default_adapters",
                return_value={ProductSourceKind.TAOBAO: adapter},
            ), self.assertRaises(TaobaoAccessBlocked) as captured:
                workflow.collect_top_product(
                    description, input_image, Path(directory), es_url="",
                    image_text_language="zh-CN",
                )

            self.assertNotIn("未找到", str(captured.exception))
            audit = json.loads((Path(directory) / "collection_audits.json").read_text(encoding="utf-8"))
            self.assertEqual(audit[0]["status"], "BLOCKED")

    def test_reference_selector_uses_local_roles_without_api_keys(self) -> None:
        """参考图选择只依赖本地角色分类，不读取文案 API key。"""
        with tempfile.TemporaryDirectory() as directory:
            paths = [Path(directory) / name for name in ("main.jpg", "尺寸图.png", "细节图.jpg")]
            for path in paths:
                Image.new("RGB", (16, 16), "white").save(path)
            result = vision.select_generation_references(paths, {"AIHUB_API_KEY": "must-not-be-read"})
        self.assertEqual(result["selection_mode"], "local_role_classification")
        self.assertEqual(len(result["selected_indices"]), 3)

    def test_single_image_description_uses_image_api(self) -> None:
        """单图入口使用生图 API 生成英文检索描述。"""
        response = {"output_text": json.dumps({
            "product_title_en": "Insulated travel bottle",
            "search_keyword_en": "insulated travel bottle",
            "product_description_en": "A lidded insulated travel bottle",
            "exact_search_queries_en": ["insulated travel bottle"],
            "reference_search_queries_en": ["travel water bottle"],
            "must_have_terms_en": ["insulated", "bottle"],
            "hard_exclusions_en": ["baby bottle"],
        })}
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "input.jpg"
            Image.new("RGB", (16, 16), "white").save(path)
            with patch.object(vision, "http_json", return_value=response), patch.object(
                vision, "vision_request_slot", return_value=nullcontext()
            ):
                result = vision.describe_single_product_image(path, {
                    "AIHUB_IMAGE_BASE_URL": "https://images.example/v1",
                    "AIHUB_IMAGE_API_KEY": "image-key",
                })
        self.assertEqual(result["provider"], "image_api")
        self.assertFalse(result["requires_txt"])
        self.assertEqual(result["product_title_en"], "Insulated travel bottle")

    def test_candidate_review_is_retrieval_only(self) -> None:
        """候选复核只使用已有检索分数，不调用视觉或文案模型。"""
        candidates = [{"id": "A", "title": "Heavy Weapon Tower", "_retrieval_score": 0.9}, {"id": "B", "title": "Other", "_retrieval_score": 0.1}]
        approved, audit = vision.review_product_candidates(candidates, {}, {"AIHUB_API_KEY": "must-not-be-read"})
        self.assertEqual(approved[0]["id"], "A")
        self.assertEqual(audit["selection_mode"], "retrieval_only")

    def test_shortlist_merges_strict_and_near_candidates(self) -> None:
        """错误的严格候选不能遮蔽搜索排名靠前的近似参考商品。"""
        strict = {
            "id": "TANK", "title": "Sci-Fi Battle Tank Miniature",
            "summary": "Tank with turret", "discoveries": [{"position": 3}],
            "designExtension": {"design_pictures": ["https://example.test/tank.jpg"]},
        }
        near = {
            "id": "TOWER", "title": "Heavy Weapon Towers Tabletop Terrain",
            "summary": "28mm cannon scenery", "discoveries": [{"position": 7}],
            "designExtension": {"design_pictures": ["https://example.test/tower.jpg"]},
        }
        description = {"must_have_terms_en": ["turret"], "hard_exclusions_en": []}
        shortlist = workflow._candidate_shortlist(
            [strict, near], description, ["sci-fi turret miniature", "heavy weapon tower"]
        )
        self.assertEqual({item["id"] for item in shortlist}, {"TANK", "TOWER"})

    def test_amazon_thumbnail_url_is_restored_to_original(self) -> None:
        """详情图下载前应移除 Amazon 缩略图尺寸修饰符。"""
        url = "https://m.media-amazon.com/images/I/example._AC_UL320_.jpg"
        self.assertEqual(
            workflow._amazon_original_image_url(url),
            "https://m.media-amazon.com/images/I/example.jpg",
        )

    def test_top_product_falls_back_to_candidate_with_enough_images(self) -> None:
        """首选商品详情图不足时应改用下一名素材完整的近似商品。"""
        first = {
            "id": "FIRST", "title": "Turret Model",
            "designExtension": {"design_pictures": ["https://example.test/one.jpg"]},
        }
        second = {
            "id": "SECOND", "title": "Weapon Tower",
            "discoveries": [{"position": 2}],
            "designExtension": {"design_pictures": [
                "https://example.test/a.jpg", "https://example.test/b.jpg", "https://example.test/c.jpg",
            ]},
        }
        description = {
            "product_title_en": "Turret Model", "search_keyword_en": "turret model",
            "exact_search_queries_en": ["weapon tower"],
        }
        with tempfile.TemporaryDirectory() as directory:
            image = Path(directory) / "input.jpg"
            Image.new("RGB", (16, 16), "white").save(image)
            with patch.object(workflow, "fetch_es_candidates", return_value=[first, second]), patch.object(
                workflow, "rank_products", return_value=[workflow.normalize_product(first), workflow.normalize_product(second)]
            ), patch.object(workflow, "run_browser_collection", return_value=([], {"returncode": 0})):
                raw_top, _, _ = workflow.collect_top_product(
                    description, image, Path(directory), es_url="http://example.test/ecom_amazon"
                )
        self.assertEqual(raw_top["id"], "FIRST")
        self.assertEqual(len(raw_top["_reference_candidate_pool"]), 2)

    def test_detail_enrichment_covers_multiple_candidates_before_selection(self) -> None:
        """首选详情被拦截时，备用候选也必须先补抓详情而不是只看缩略图。"""
        first = {
            "id": "FIRST", "title": "Turret Model",
            "designExtension": {"design_pictures": ["https://example.test/first.jpg"]},
        }
        second = {
            "id": "SECOND", "title": "Weapon Tower",
            "designExtension": {"design_pictures": ["https://example.test/second-thumb.jpg"]},
        }
        enriched_first = {**first, "detail_status": "captcha_or_robot_page"}
        enriched_second = {
            **second, "detail_status": "success",
            "designExtension": {"design_pictures": [
                "https://example.test/a.jpg", "https://example.test/b.jpg", "https://example.test/c.jpg",
            ]},
        }
        description = {
            "product_title_en": "Turret Model", "search_keyword_en": "turret model",
            "exact_search_queries_en": ["weapon tower"],
        }
        with tempfile.TemporaryDirectory() as directory:
            image = Path(directory) / "input.jpg"
            Image.new("RGB", (16, 16), "white").save(image)
            with patch.object(workflow, "fetch_es_candidates", return_value=[first, second]), patch.object(
                workflow, "run_browser_collection", return_value=([enriched_first, enriched_second], {"detail_succeeded": 1})
            ) as browser:
                raw_top, _, _ = workflow.collect_top_product(
                    description, image, Path(directory), es_url="http://example.test/ecom_amazon", config={}
                )
            browser.assert_called_once()
            self.assertEqual(browser.call_args.kwargs["details"], 2)
            self.assertEqual(raw_top["id"], "FIRST")
            self.assertEqual(len(raw_top["_reference_candidate_pool"]), 2)

    def test_reference_download_switches_after_actual_filtering(self) -> None:
        """首选图片不足时，跨候选拼接达到正常三张目标。"""
        first = {"id": "FIRST", "designExtension": {"design_pictures": ["https://example.test/one.jpg"]}}
        second = {"id": "SECOND", "designExtension": {"design_pictures": [
            "https://example.test/a.jpg", "https://example.test/b.jpg", "https://example.test/c.jpg",
        ]}}
        with tempfile.TemporaryDirectory() as directory:
            reference_paths = [Path(directory) / f"ref-{index}.jpg" for index in range(3)]
            patterns = (
                lambda x, y: x >= 32,
                lambda x, y: y >= 32,
                lambda x, y: (x >= 32) == (y >= 32),
            )
            for path, pattern in zip(reference_paths, patterns):
                image = Image.new("RGB", (64, 64), "black")
                for x in range(64):
                    for y in range(64):
                        if pattern(x, y):
                            image.putpixel((x, y), (255, 255, 255))
                image.save(path)
            with patch.object(
                workflow, "_shared_download_single_reference_candidate",
                side_effect=[
                    {"candidate_url_count": 1, "downloaded": [], "accepted": [], "failures": [{"error": "blocked"}]},
                    {"candidate_url_count": 3, "downloaded": [str(path) for path in reference_paths], "accepted": [], "failures": []},
                ],
            ) as downloader:
                paths = workflow.download_reference_candidates(
                    {**first, "_reference_candidate_pool": [first, second]},
                    Path(directory) / "reference_candidates",
                )
        self.assertEqual(paths, reference_paths)
        self.assertEqual(downloader.call_count, 2)

    def test_one_external_image_from_partial_pool_is_enough(self) -> None:
        """候选池耗尽时至少一张有效外图即可继续，Top1 留在有图商品。"""
        first = {"id": "FIRST", "title": "Turret Model", "_retrieval_score": 0.8}
        second = {"id": "SECOND", "title": "Weapon Tower", "_retrieval_score": 0.7}
        with tempfile.TemporaryDirectory() as directory:
            image_path = Path(directory) / "reference.jpg"
            Image.new("RGB", (64, 64), "blue").save(image_path)
            with patch.object(
                workflow, "_shared_download_single_reference_candidate",
                side_effect=[
                    {"candidate_url_count": 1, "downloaded": [], "accepted": [], "failures": [{"error": "blocked"}]},
                    {"candidate_url_count": 1, "downloaded": [str(image_path)], "accepted": [{"file": str(image_path), "url": "https://example.test/ref.jpg"}], "failures": []},
                ],
            ):
                result = workflow.download_reference_candidates(
                    {**first, "_reference_candidate_pool": [first, second]},
                    Path(directory) / "reference_candidates",
                )
        self.assertEqual(result, [image_path])

    def test_excluded_candidate_is_not_used_to_complete_reference_pool(self) -> None:
        """硬排除候选不进入跨商品参考图拼接。"""
        first = {"id": "FIRST", "title": "Turret Model"}
        excluded = {"id": "EXCLUDED", "title": "Baby bottle turret"}
        with tempfile.TemporaryDirectory() as directory:
            with patch.object(workflow, "_shared_download_single_reference_candidate", return_value={
                "candidate_url_count": 0, "downloaded": [], "accepted": [], "failures": [],
            }) as downloader:
                raw_top = {
                    **first,
                    "_hard_exclusions": ["baby bottle"],
                    "_reference_candidate_pool": [first, excluded],
                }
                with self.assertRaises(RuntimeError):
                    workflow.download_reference_candidates(raw_top, Path(directory) / "reference_candidates")
        self.assertEqual(downloader.call_count, 1)


if __name__ == "__main__":
    unittest.main()
