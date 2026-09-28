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
    TOP_PRODUCT_COUNT,
    TaobaoAccessBlocked,
    TaobaoCollectionStatus,
)
from app.single_image_generation import workflow
from app.vision.contracts import ExternalReferenceUnavailable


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

    def test_ecom_result_only_starts_one_top1_detail_collection(self) -> None:
        """内网候选命中后不再浏览器搜索，只允许补全选定 Top1 一次。"""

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
            detail_audit = {"detail_attempted": 1, "detail_succeeded": 1}
            with patch.object(workflow, "fetch_es_candidates", return_value=[record]), patch.object(
                workflow, "rank_products", return_value=[workflow.normalize_product(record)]
            ), patch.object(
                workflow, "_shared_select_top_candidate_by_thumbnail", side_effect=lambda records, *_args, **_kwargs: records[0],
            ), patch.object(
                workflow, "run_browser_collection",
                return_value=([{**record, "detail_status": "success"}], detail_audit),
            ) as browser:
                _, source, _ = workflow.collect_top_product(
                    description,
                    input_image,
                    Path(directory),
                    es_url="http://example.test/ecom_amazon",
                )
            self.assertEqual(source, "ecom_amazon")
            browser.assert_called_once()
            self.assertEqual(browser.call_args.kwargs["details"], 1)
            self.assertIsNotNone(browser.call_args.kwargs["products_in"])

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
            search_audit = {"operation": "search", "returncode": 0}
            detail_audit = {"operation": "detail", "detail_attempted": 1}
            with patch.object(workflow, "fetch_es_candidates", return_value=[]), patch.object(
                workflow, "run_browser_collection",
                side_effect=[([record], search_audit), ([{**record, "detail_status": "success"}], detail_audit)],
            ), patch.object(
                workflow, "rank_products", return_value=[workflow.normalize_product(record)]
            ), patch.object(
                workflow, "_shared_select_top_candidate_by_thumbnail", side_effect=lambda records, *_args, **_kwargs: records[0],
            ):
                _, source, audits = workflow.collect_top_product(
                    description,
                    input_image,
                    Path(directory),
                    es_url="http://example.test/ecom_amazon",
                )
            self.assertEqual(source, "local_browser")
            self.assertEqual(audits, [search_audit, detail_audit])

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

    def test_shortlist_keeps_only_the_top_ten_ranked_candidates(self) -> None:
        """文本与公开排名阶段只能把前十名交给详情和视觉比较。"""

        candidates = [
            {
                "id": f"ITEM-{position}",
                "title": f"Turret Model Variant {position}",
                "summary": "Tabletop turret model",
                "discoveries": [{"position": position}],
                "designExtension": {
                    "design_pictures": [f"https://example.test/{position}.jpg"],
                },
            }
            for position in range(1, TOP_PRODUCT_COUNT + 3)
        ]
        shortlist = workflow._candidate_shortlist(
            candidates,
            {"must_have_terms_en": ["turret", "model"], "hard_exclusions_en": []},
            ["turret model"],
        )

        self.assertEqual(len(shortlist), TOP_PRODUCT_COUNT)
        self.assertEqual(
            [item["id"] for item in shortlist],
            [f"ITEM-{position}" for position in range(1, TOP_PRODUCT_COUNT + 1)],
        )

    def test_amazon_thumbnail_url_is_restored_to_original(self) -> None:
        """详情图下载前应移除 Amazon 缩略图尺寸修饰符。"""
        url = "https://m.media-amazon.com/images/I/example._AC_UL320_.jpg"
        self.assertEqual(
            workflow._amazon_original_image_url(url),
            "https://m.media-amazon.com/images/I/example.jpg",
        )

    def test_top_product_keeps_only_selected_top1_in_reference_pool(self) -> None:
        """视觉决选完成后，断点快照候选池只能保留选定 Top1。"""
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
            ), patch.object(
                workflow, "_shared_select_top_candidate_by_thumbnail", side_effect=lambda records, *_args, **_kwargs: records[0],
            ), patch.object(workflow, "run_browser_collection", return_value=([], {"detail_attempted": 1})):
                raw_top, _, _ = workflow.collect_top_product(
                    description, image, Path(directory), es_url="http://example.test/ecom_amazon"
                )
        self.assertEqual(raw_top["id"], "FIRST")
        self.assertEqual([item["id"] for item in raw_top["_reference_candidate_pool"]], ["FIRST"])

    def test_detail_enrichment_only_covers_selected_top1(self) -> None:
        """详情补全必须发生在视觉决选后，且请求中只能包含最终 Top1。"""
        first = {
            "id": "FIRST", "title": "Turret Model",
            "designExtension": {"design_pictures": ["https://example.test/first.jpg"]},
        }
        second = {
            "id": "SECOND", "title": "Weapon Tower",
            "designExtension": {"design_pictures": ["https://example.test/second-thumb.jpg"]},
        }
        enriched_first = {**first, "detail_status": "captcha_or_robot_page"}
        description = {
            "product_title_en": "Turret Model", "search_keyword_en": "turret model",
            "exact_search_queries_en": ["weapon tower"],
        }
        with tempfile.TemporaryDirectory() as directory:
            image = Path(directory) / "input.jpg"
            Image.new("RGB", (16, 16), "white").save(image)
            with patch.object(workflow, "fetch_es_candidates", return_value=[first, second]), patch.object(
                workflow, "_shared_select_top_candidate_by_thumbnail", side_effect=lambda records, *_args, **_kwargs: records[0],
            ), patch.object(
                workflow, "run_browser_collection", return_value=([enriched_first], {"detail_attempted": 1})
            ) as browser:
                raw_top, _, _ = workflow.collect_top_product(
                    description, image, Path(directory), es_url="http://example.test/ecom_amazon", config={}
                )
            browser.assert_called_once()
            self.assertEqual(browser.call_args.kwargs["details"], 1)
            detail_input = json.loads(browser.call_args.kwargs["products_in"].read_text(encoding="utf-8"))
            self.assertEqual([item["id"] for item in detail_input], ["FIRST"])
            self.assertEqual(raw_top["id"], "FIRST")
            self.assertEqual(raw_top["detail_status"], "captcha_or_robot_page")
            self.assertEqual([item["id"] for item in raw_top["_reference_candidate_pool"]], ["FIRST"])

    def test_taobao_detail_enrichment_only_requests_selected_top1(self) -> None:
        """淘宝详情请求只能包含视觉阶段选中的一件商品，且 limit 固定为一。"""

        candidates = [
            {
                "id": "FIRST",
                "title": "机械炮塔模型",
                "summary": "桌面机械炮塔模型",
                "discoveries": [{"position": 1}],
                "detail_status": "not_attempted",
                "designExtension": {"design_pictures": ["https://example.test/first-thumb.jpg"]},
            },
            {
                "id": "SECOND",
                "title": "机械炮塔模型配件",
                "summary": "相似机械炮塔模型",
                "discoveries": [{"position": 2}],
                "detail_status": "not_attempted",
                "designExtension": {"design_pictures": ["https://example.test/second-thumb.jpg"]},
            },
        ]
        enriched = [{
            **candidates[0],
            "detail_status": "success",
            "designExtension": {"design_pictures": [
                "https://example.test/first-a.jpg",
                "https://example.test/first-b.jpg",
                "https://example.test/first-c.jpg",
            ]},
        }]

        class RecordingAdapter:
            def __init__(self) -> None:
                self.detail_requests = []

            def collect_candidates(self, _request):
                return ProductCollectionResult(
                    source=ProductSourceKind.TAOBAO,
                    operation=CollectionOperation.SEARCH,
                    records=candidates,
                    audit={"status": TaobaoCollectionStatus.SUCCESS, "parsed_count": len(candidates)},
                )

            def enrich_details(self, request):
                self.detail_requests.append(request)
                return ProductCollectionResult(
                    source=ProductSourceKind.TAOBAO,
                    operation=CollectionOperation.DETAIL,
                    records=enriched,
                    audit={"detail_succeeded": 1},
                )

        adapter = RecordingAdapter()
        description = {
            "product_title_zh": "机械炮塔模型",
            "search_keyword_zh": "机械炮塔模型",
            "exact_search_queries_zh": ["机械炮塔模型"],
            "must_have_terms_zh": ["机械炮塔"],
            "hard_exclusions_zh": [],
        }
        with tempfile.TemporaryDirectory() as directory:
            image = Path(directory) / "input.jpg"
            Image.new("RGB", (16, 16), "white").save(image)
            with patch.object(
                workflow,
                "default_adapters",
                return_value={ProductSourceKind.TAOBAO: adapter},
            ), patch.object(
                workflow, "_shared_select_top_candidate_by_thumbnail", side_effect=lambda records, *_args, **_kwargs: records[0],
            ):
                raw_top, _, _ = workflow.collect_top_product(
                    description,
                    image,
                    Path(directory),
                    es_url="",
                    config={},
                    product_source=ProductSourceKind.TAOBAO,
                )

        self.assertEqual(len(adapter.detail_requests), 1)
        self.assertEqual(adapter.detail_requests[0].limit, 1)
        self.assertEqual([item["id"] for item in adapter.detail_requests[0].records], ["FIRST"])
        self.assertEqual(raw_top["detail_status"], "success")

    def test_browser_start_failure_is_not_retried_in_same_run(self) -> None:
        """Top1 详情浏览器启动失败后，本轮不得再次启动详情采集。"""

        candidate = {
            "id": "FIRST",
            "title": "Turret Model",
            "summary": "Tabletop turret model",
            "designExtension": {"design_pictures": ["https://example.test/thumb.jpg"]},
        }
        description = {
            "product_title_en": "Turret Model",
            "search_keyword_en": "turret model",
            "exact_search_queries_en": ["turret model"],
        }
        failure = {**candidate, "detail_status": "browser_start_failed"}
        audit = {
            "detail_planned": 1,
            "detail_attempted": 0,
            "issues": [{"stage": "browser", "error": "Chromium failed to start"}],
        }
        with tempfile.TemporaryDirectory() as directory:
            image = Path(directory) / "input.jpg"
            Image.new("RGB", (16, 16), "white").save(image)
            with patch.object(workflow, "fetch_es_candidates", return_value=[candidate]), patch.object(
                workflow, "_shared_select_top_candidate_by_thumbnail", side_effect=lambda records, *_args, **_kwargs: records[0],
            ), patch.object(
                workflow, "run_browser_collection", return_value=([failure], audit),
            ) as browser:
                raw_top, _, audits = workflow.collect_top_product(
                    description, image, Path(directory), es_url="http://example.test/ecom_amazon",
                )

        browser.assert_called_once()
        self.assertEqual(raw_top["detail_status"], "browser_start_failed")
        self.assertEqual(audits, [audit])

    def test_reference_download_never_switches_to_backup_candidate(self) -> None:
        """Top1 没有有效图片时必须失败，不能改用备用商品或跨商品拼图。"""
        first = {"id": "FIRST", "designExtension": {"design_pictures": ["https://example.test/one.jpg"]}}
        second = {"id": "SECOND", "designExtension": {"design_pictures": [
            "https://example.test/a.jpg", "https://example.test/b.jpg", "https://example.test/c.jpg",
        ]}}
        with tempfile.TemporaryDirectory() as directory, patch.object(
            workflow,
            "_shared_download_single_reference_candidate",
            side_effect=[
                {"candidate_url_count": 1, "downloaded": [], "accepted": [], "failures": [{"error": "blocked"}]},
                {"candidate_url_count": 3, "downloaded": ["must-not-be-used.jpg"], "accepted": [], "failures": []},
            ],
        ) as downloader:
            with self.assertRaises(ExternalReferenceUnavailable):
                workflow.download_reference_candidates(
                    {**first, "_reference_candidate_pool": [first, second]},
                    Path(directory) / "reference_candidates",
                )
            audit = json.loads((Path(directory) / "reference_downloads.json").read_text(encoding="utf-8"))

        self.assertEqual(downloader.call_count, 1)
        self.assertEqual(downloader.call_args.args[0]["id"], "FIRST")
        self.assertEqual(audit["candidate_limit"], 1)

    def test_reference_download_only_visits_selected_top1(self) -> None:
        """即使记录仍携带 Top10 快照，参考图下载也只能访问当前 Top1。"""

        candidates = [
            {"id": f"ITEM-{index}", "title": f"Turret model {index}", "_retrieval_score": 1 - index / 100}
            for index in range(TOP_PRODUCT_COUNT + 2)
        ]
        with tempfile.TemporaryDirectory() as directory, patch.object(
            workflow,
            "_shared_download_single_reference_candidate",
            return_value={"candidate_url_count": 0, "downloaded": [], "accepted": [], "failures": []},
        ) as downloader:
            raw_top = {**candidates[0], "_reference_candidate_pool": candidates}
            with self.assertRaises(ExternalReferenceUnavailable):
                workflow.download_reference_candidates(
                    raw_top,
                    Path(directory) / "reference_candidates",
                )

            attempted_ids = [call.args[0]["id"] for call in downloader.call_args_list]
            audit = json.loads((Path(directory) / "reference_downloads.json").read_text(encoding="utf-8"))

        self.assertEqual(downloader.call_count, 1)
        self.assertEqual(attempted_ids, ["ITEM-0"])
        self.assertEqual(audit["candidate_limit"], 1)

    def test_visual_similarity_weight_can_overturn_public_rank_top_one(self) -> None:
        """Top10 内视觉满分候选应以 60% 权重超过公开排名第一名。"""

        first = {"id": "PUBLIC-FIRST", "title": "Turret model", "_retrieval_score": 1.0}
        visual = {"id": "VISUAL-FIRST", "title": "Similar turret model", "_retrieval_score": 0.0}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            input_image = root / "input.jpg"
            first_image = root / "public-first.jpg"
            visual_image = root / "visual-first.jpg"
            Image.new("RGB", (64, 64), "gray").save(input_image)
            for path, horizontal in ((first_image, False), (visual_image, True)):
                candidate_image = Image.new("RGB", (64, 64), "black")
                for x in range(64):
                    for y in range(64):
                        is_white = y >= 32 if horizontal else x >= 32
                        if is_white:
                            candidate_image.putpixel((x, y), (255, 255, 255))
                candidate_image.save(path)

            image_by_id = {first["id"]: first_image, visual["id"]: visual_image}

            def fake_download(candidate, _destination, _source):
                path = image_by_id[candidate["id"]]
                return {
                    "candidate_url_count": 1,
                    "downloaded": [str(path)],
                    "accepted": [{"file": str(path.resolve()), "url": f"https://example.test/{path.name}"}],
                    "failures": [],
                }

            first["designExtension"] = {"design_pictures": [
                "https://example.test/public-first-a.jpg", "https://example.test/public-first-b.jpg",
            ]}
            visual["designExtension"] = {"design_pictures": [
                "https://example.test/visual-first-a.jpg", "https://example.test/visual-first-b.jpg",
            ]}
            seen_thumbnail_counts = []

            def one_thumbnail_download(candidate, destination, source):
                seen_thumbnail_counts.append(len(workflow.normalize_product(candidate).image_urls))
                return fake_download(candidate, destination, source)

            with patch(
                "app.vision.image_features.extract_image_features",
                return_value={"feature": "stub"},
            ), patch(
                "app.vision.image_features.compare_image_sets",
                side_effect=[{"score": 0.0}, {"score": 1.0}],
            ):
                raw_top = workflow._shared_select_top_candidate_by_thumbnail(
                    [first, visual],
                    [input_image],
                    root / "top10_thumbnails",
                    download_one=one_thumbnail_download,
                )

            audit = json.loads((root / "top1_selection.json").read_text(encoding="utf-8"))

        self.assertEqual(raw_top["id"], "VISUAL-FIRST")
        self.assertEqual(seen_thumbnail_counts, [1, 1])
        self.assertEqual(audit["top1_candidate_id"], "VISUAL-FIRST")
        self.assertEqual(audit["score_weights"], {"public_rank": 0.4, "visual_similarity": 0.6})
        self.assertEqual(
            [item["candidate_id"] for item in audit["candidate_scores"]],
            ["VISUAL-FIRST", "PUBLIC-FIRST"],
        )
        self.assertEqual(
            sorted(item["composite_score"] for item in audit["candidate_scores"]),
            [0.4, 0.6],
        )

    def test_semantic_gate_rejects_unrelated_public_rank_winner(self) -> None:
        """公开排名和低层视觉都更高的异类商品不能击败同品类候选。"""

        unrelated = {
            "id": "ROBOT", "title": "Poseable Robot", "_retrieval_score": 1.0,
            "designExtension": {"design_pictures": ["https://example.test/robot.jpg"]},
        }
        matching = {
            "id": "MECHANISM", "title": "Mechanical Cam Slider", "_retrieval_score": 0.0,
            "designExtension": {"design_pictures": ["https://example.test/mechanism.jpg"]},
        }
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            input_image = root / "input.jpg"
            Image.new("RGB", (64, 64), "gray").save(input_image)
            paths = {}
            for candidate, color in ((unrelated, "black"), (matching, "yellow")):
                path = root / f"{candidate['id']}.jpg"
                Image.new("RGB", (64, 64), color).save(path)
                paths[candidate["id"]] = path

            def fake_download(candidate, _destination, _source):
                path = paths[candidate["id"]]
                return {
                    "candidate_url_count": 1, "downloaded": [str(path)],
                    "accepted": [{"file": str(path.resolve()), "url": f"https://example.test/{path.name}"}],
                    "failures": [],
                }

            def semantic_review(_records):
                return {"available": True, "candidates": [
                    {
                        "candidate_index": 1, "category_match": 0.1, "structure_match": 0.2,
                        "appearance_match": 0.8, "semantic_score": 0.21,
                        "same_product_type": False, "reference_usable": False,
                        "hard_conflict": True, "reason": "robot is a different product class",
                    },
                    {
                        "candidate_index": 2, "category_match": 0.9, "structure_match": 0.8,
                        "appearance_match": 0.7, "semantic_score": 0.84,
                        "same_product_type": True, "reference_usable": True,
                        "hard_conflict": False, "reason": "same mechanical product type",
                    },
                ]}

            with patch(
                "app.vision.image_features.extract_image_features", return_value={"feature": "stub"},
            ), patch(
                "app.vision.image_features.compare_image_sets",
                side_effect=[{"score": 1.0}, {"score": 0.0}],
            ):
                selected = workflow._shared_select_top_candidate_by_thumbnail(
                    [unrelated, matching], [input_image], root / "top10_thumbnails",
                    download_one=fake_download, semantic_reviewer=semantic_review,
                )

            audit = json.loads((root / "top1_selection.json").read_text(encoding="utf-8"))

        self.assertEqual(selected["id"], "MECHANISM")
        self.assertEqual(audit["selection_mode"], "thumbnail_semantic_70_retrieval_20_visual_10")
        self.assertEqual(audit["score_weights"], {
            "semantic_similarity": 0.7, "public_rank": 0.2, "visual_similarity": 0.1,
        })
        rejected = next(item for item in audit["candidate_scores"] if item["candidate_id"] == "ROBOT")
        self.assertFalse(rejected["semantic_gate"]["passed"])
        self.assertIsNone(rejected["composite_score"])

    def test_semantic_gate_failure_selects_best_available_with_audit(self) -> None:
        """全部候选异类时也必须选出最佳可用 Top1，并保留降级原因。"""

        candidate = {
            "id": "ROBOT", "title": "Poseable Robot", "_retrieval_score": 1.0,
            "designExtension": {"design_pictures": ["https://example.test/robot.jpg"]},
        }
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            image = root / "image.jpg"
            Image.new("RGB", (64, 64), "black").save(image)

            def fake_download(*_args):
                return {
                    "candidate_url_count": 1, "downloaded": [str(image)],
                    "accepted": [{"file": str(image.resolve()), "url": "https://example.test/robot.jpg"}],
                    "failures": [],
                }

            semantic = lambda _records: {"available": True, "candidates": [{
                "candidate_index": 1, "category_match": 0.1, "structure_match": 0.1,
                "appearance_match": 0.5, "semantic_score": 0.14,
                "same_product_type": False, "reference_usable": False,
                "hard_conflict": True, "reason": "different product class",
            }]}
            selected = workflow._shared_select_top_candidate_by_thumbnail(
                [candidate], [image], root / "top10_thumbnails",
                download_one=fake_download, semantic_reviewer=semantic,
            )
            audit = json.loads((root / "top1_selection.json").read_text(encoding="utf-8"))

        self.assertEqual(selected["id"], "ROBOT")
        self.assertEqual(audit["selection_mode"], "thumbnail_semantic_best_available_degraded")
        self.assertIn("degraded_best_available", audit["candidate_scores"][0]["semantic_gate"]["reasons"])
        self.assertIsNone(audit["selection_error"])

    def test_one_external_image_from_top1_is_enough(self) -> None:
        """已选 Top1 只要有一张有效外图即可继续，不需要向备用商品补图。"""
        first = {"id": "FIRST", "title": "Turret Model", "_retrieval_score": 0.8}
        second = {"id": "SECOND", "title": "Weapon Tower", "_retrieval_score": 0.7}
        with tempfile.TemporaryDirectory() as directory:
            image_path = Path(directory) / "reference.jpg"
            Image.new("RGB", (64, 64), "blue").save(image_path)
            with patch.object(
                workflow, "_shared_download_single_reference_candidate",
                return_value={
                    "candidate_url_count": 1,
                    "downloaded": [str(image_path)],
                    "accepted": [{"file": str(image_path), "url": "https://example.test/ref.jpg"}],
                    "failures": [],
                },
            ) as downloader:
                result = workflow.download_reference_candidates(
                    {**first, "_reference_candidate_pool": [first, second]},
                    Path(directory) / "reference_candidates",
                )
        self.assertEqual(result, [image_path])
        self.assertEqual(downloader.call_count, 1)
        self.assertEqual(downloader.call_args.args[0]["id"], "FIRST")

    def test_backup_pool_is_ignored_during_reference_download(self) -> None:
        """参考图阶段忽略备用池，即使备用商品可用也不得发起第二次下载。"""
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
