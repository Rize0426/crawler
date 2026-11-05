from __future__ import annotations

import inspect
import base64
import hashlib
import json
import sys
import tempfile
import unittest
from contextlib import nullcontext
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from openpyxl import load_workbook
from PIL import Image, ImageDraw

from app.pipeline import stages as pipeline_stages
from app.pipeline import detail_budget as pipeline_detail_budget
from app.pipeline import detail_enrichment as pipeline_detail_enrichment
from app.pipeline import ranking as pipeline_ranking
from app.pipeline import search as pipeline_search
from app.assets.oss import OssAssetStore, sha256_file, upload_pipeline_assets
from app.config import image_api_connection, validate_service_config, vision_description_models
from app.domain.contracts import AssetRole, ImageTextLanguage, InputAsset, ProductDraft
from app.export.excel import _asset_values, _validate_row, load_product_facts, write_import_draft
from app.generation import images as image_generation
from app.generation import text as text_generation
from app.http_client import HttpRequestError
from app.pipeline.context import ServiceOptions, context_from_product
from app.paths import (
    ASSET_GUIDE,
    IMAGE_MODULES_CONFIG,
    IMAGE_PROMPT,
    IMAGE_PROMPT_CHINESE,
    REFERENCE_IMAGES,
    IMPORT_TEMPLATE,
    SEED_IMAGE,
    SEED_TXT,
    image_prompt_path,
)
from app.product_utils import parse_compact_count
from app.product_utils import normalize_product
from app.product_sources.contracts import MAX_DETAIL_ENRICHMENT_COUNT, TOP_PRODUCT_COUNT
from app.seed import extract_seed_content
from app.validation import validate_startup


class PipelineLogicTests(unittest.TestCase):
    def setUp(self) -> None:
        gate = patch.object(image_generation, "image_request_slot", side_effect=lambda **_: nullcontext())
        gate.start()
        self.addCleanup(gate.stop)

    def test_seed_files_are_resolved_from_initial_sample(self) -> None:
        self.assertEqual(SEED_TXT.parent.name, "initial-samples")
        self.assertEqual(ASSET_GUIDE.parent.name, "initial-samples")
        self.assertEqual(SEED_TXT.parent.parent.name, "resources")
        self.assertTrue(SEED_IMAGE.is_file())
        self.assertTrue(all(path.is_file() for path in REFERENCE_IMAGES))

    def test_import_template_is_resolved_from_resources(self) -> None:
        self.assertEqual(IMPORT_TEMPLATE.parent.name, "resources")
        self.assertTrue(IMPORT_TEMPLATE.is_file())

    def test_extracts_suggested_english_title(self) -> None:
        text = SEED_TXT.read_text(encoding="utf-8-sig")
        seed = extract_seed_content(text)
        self.assertTrue(seed["title"])
        self.assertRegex(seed["title"], r"[A-Za-z]")

    def test_image_prompt_and_modules_are_product_independent_resources(self) -> None:
        self.assertEqual(IMAGE_PROMPT.parent.name, "resources")
        self.assertEqual(IMAGE_MODULES_CONFIG.parent.name, "resources")
        seed = extract_seed_content(SEED_TXT.read_text(encoding="utf-8-sig"))
        template = IMAGE_PROMPT.read_text(encoding="utf-8-sig")
        self.assertNotIn(seed["title"], template)
        prompt = image_generation.image_prompt("测试", seed["title"], template, external_reference_count=1)
        self.assertIn("@图片1", prompt)
        self.assertIn("@图片2", prompt)
        self.assertIn("{{product_copy}}", template)

    def test_four_image_modules_have_distinct_themes(self) -> None:
        modules = image_generation.load_image_modules(IMAGE_MODULES_CONFIG)
        slots = [module["slot"] for module in modules]
        descriptions = "\n".join(module["brief"] for module in modules)
        self.assertEqual(len(slots), 4)
        self.assertEqual(len(set(slots)), 4)
        for theme in ("生活场景图", "细节 / 特写图", "卖点 / 功能图", "尺寸与规格图"):
            self.assertIn(theme, descriptions)
        self.assertNotIn("英文标签必须", descriptions)
        self.assertIn("服从当前任务的图片文案语言", descriptions)

    def test_prompt_renders_current_context_and_reserves_safe_area(self) -> None:
        template = IMAGE_PROMPT.read_text(encoding="utf-8-sig")
        prompt = image_generation.image_prompt("尺寸与规格图", "Insulated Travel Bottle", template)
        self.assertIn("Insulated Travel Bottle", prompt)
        self.assertIn("@图片1", prompt)
        self.assertIn("本次单张图片生成主题：尺寸与规格图", prompt)
        self.assertNotIn("{{product_copy}}", prompt)

    def test_image_prompt_language_is_runtime_only(self) -> None:
        template_bytes = IMAGE_PROMPT.read_bytes()
        template = template_bytes.decode("utf-8-sig")
        chinese = image_generation.image_prompt("卖点图", "Travel Bottle", template, "zh-CN")
        english = image_generation.image_prompt("卖点图", "Travel Bottle", template, "en")
        self.assertIn("图片文案语言：zh-CN", chinese)
        self.assertIn("必须使用简体中文", chinese)
        self.assertIn("图片文案语言：en", english)
        self.assertIn("必须使用英文", english)
        self.assertEqual(IMAGE_PROMPT.read_bytes(), template_bytes)

    def test_image_prompt_declares_actual_reference_count_and_quality_guards(self) -> None:
        """参考不足三张时必须覆盖模板泛化编号，并约束文字和标注残片。"""

        template = IMAGE_PROMPT_CHINESE.read_text(encoding="utf-8-sig")
        prompt = image_generation.image_prompt(
            "细节 / 特写图",
            "商品标题：四足机械造型玩具\n商品名称：机械玩具\n商品信息：结构稳固",
            template,
            "zh-CN",
            external_reference_count=1,
        )

        self.assertIn("@图片1 是唯一商品身份来源", prompt)
        self.assertIn("@图片2 至 @图片2 仅提供布局", prompt)
        self.assertIn("不得复制、替换或融合其中的商品", prompt)
        self.assertNotIn("参考 @图片2 、 @图片3 、 @图片4", prompt)
        self.assertIn("画布必须按 3:4 竖版构图", prompt)
        self.assertIn("不得自行改写、拼造或生成近似汉字", prompt)
        self.assertIn("禁止虚线、点线、悬空线段、半截箭头", prompt)
        self.assertIn("保持商品图原有外形、比例、颜色、连接与组装状态", prompt)

    def test_image_quality_is_configurable_with_safe_default(self) -> None:
        self.assertEqual(image_generation.image_generation_quality({}), "high")
        self.assertEqual(
            image_generation.image_generation_quality({"AIHUB_IMAGE_QUALITY": "low"}), "low",
        )
        self.assertEqual(
            image_generation.image_generation_quality({"AIHUB_IMAGE_QUALITY": "unsupported"}), "high",
        )
        payload = image_generation.build_image_payload(
            {"AIHUB_IMAGE_MODEL": "image", "AIHUB_TEXT_MODEL": "text", "AIHUB_IMAGE_QUALITY": "medium"},
            "prompt", [],
        )
        self.assertEqual(payload["tools"][0]["quality"], "medium")
        self.assertEqual(image_generation.image_generation_retries({}), 2)
        self.assertEqual(image_generation.image_generation_retries({"AIHUB_IMAGE_RETRIES": "1"}), 1)
        self.assertEqual(image_generation.image_generation_retries({"AIHUB_IMAGE_RETRIES": "9"}), 2)
        self.assertEqual(image_generation.image_generation_retries({"AIHUB_IMAGE_RETRIES": "invalid"}), 2)

    def test_platform_template_only_supplies_single_image_style(self) -> None:
        template = IMAGE_PROMPT.read_text(encoding="utf-8-sig")
        self.assertEqual(template.count("{{product_copy}}"), 1)
        self.assertIn("16:9", template)
        self.assertNotIn("Hero", template)
        self.assertNotIn("@图片", template)
        self.assertLess(len(template), 300)

    def test_image_prompt_template_is_selected_by_language(self) -> None:
        """运行时语言必须解析到各自模板，不允许调用方猜测文件名。"""

        self.assertEqual(image_prompt_path(ImageTextLanguage.EN), IMAGE_PROMPT)
        self.assertEqual(image_prompt_path("zh-CN"), IMAGE_PROMPT_CHINESE)
        self.assertEqual(image_prompt_path("zh-CN", "amazon").name, "image_prompt_template_亚马逊中文.txt")
        self.assertEqual(image_prompt_path("zh-CN", "taobao").name, "image_prompt_template_淘宝.txt")
        self.assertEqual(IMAGE_PROMPT.name, "image_prompt_template_亚马逊英文.txt")
        self.assertEqual(IMAGE_PROMPT_CHINESE.name, "image_prompt_template_淘宝.txt")

    def test_batch_image_stage_uses_shared_reference_service(self) -> None:
        """Web 批次生图阶段必须使用统一的参考图下载与去重服务。"""

        source = inspect.getsource(pipeline_stages.generate_images)
        self.assertIn("ensure_generation_references", source)
        self.assertIn("source=route.source", source)
        self.assertIn("current.seed_images[:1]", source)

    def test_batch_image_stage_injects_full_product_text_and_routes_reference_source(self) -> None:
        """批次生图必须注入完整商品信息 TXT，并按语言路由参考图数据源。"""

        source = inspect.getsource(pipeline_stages.generate_images)
        self.assertIn('current.seed_listing_path.read_text(encoding="utf-8-sig").strip()', source)
        self.assertIn("source=route.source", source)
        self.assertNotIn('seed["title"]', source)

    def test_worker_stage_reuse_is_scoped_to_image_text_language(self) -> None:
        """切换中英文时必须重跑采集、生图等阶段，不能复用另一条数据源的结果。"""

        from app.worker.actors import _stage_idempotency_key

        common = ("product-id", 3, "collect_candidates", "v1")
        english = _stage_idempotency_key(*common, ImageTextLanguage.EN)
        chinese = _stage_idempotency_key(*common, ImageTextLanguage.ZH_CN)

        self.assertNotEqual(english, chinese)
        self.assertEqual(english, _stage_idempotency_key(*common, "en"))

    def test_chinese_image_prompt_delegates_content_to_slot_contract(self) -> None:
        """平台风格与槽位内容各定义一次，避免重复堆叠。"""

        template = IMAGE_PROMPT_CHINESE.read_text(encoding="utf-8-sig")
        self.assertEqual(template.count("{{product_copy}}"), 1)
        self.assertIn("槽位合同", template)
        self.assertNotIn("【参考图使用】", template)
        self.assertLess(len(template), 300)

    def test_vision_description_reuses_image_api_with_ordered_models(self) -> None:
        """视觉描述复用生图 API 地址和密钥，但使用独立的文本视觉模型顺序。"""

        config = {
            "AIHUB_BASE_URL": "https://general.example/v1",
            "AIHUB_API_KEY": "general-key",
            "AIHUB_IMAGE_BASE_URL": "https://images.example/v1",
            "AIHUB_IMAGE_API_KEY": "image-key",
        }
        self.assertEqual(image_api_connection(config), ("https://images.example/v1", "image-key"))
        self.assertEqual(vision_description_models(config), ("gpt-5.6-sol", "gpt-5.5"))
        issues = validate_service_config(
            config,
            require_text=False,
            require_image=False,
            require_oss=False,
            require_vision=True,
        )
        self.assertFalse(any(issue["level"] == "error" for issue in issues))

    def test_invalid_text_fallback_api_style_fails_config_validation(self) -> None:
        issues = validate_service_config(
            {
                "AIHUB_BASE_URL": "https://general.example/v1",
                "AIHUB_API_KEY": "general-key",
                "AIHUB_TEXT_MODEL": "gpt-primary",
                "AIHUB_TEXT_FALLBACK_BASE_URL": "https://fallback.example/v1",
                "AIHUB_TEXT_FALLBACK_API_KEY": "fallback-key",
                "AIHUB_TEXT_FALLBACK_MODEL": "gpt-5.6-luna",
                "AIHUB_TEXT_FALLBACK_API_STYLE": "invalid-style",
            },
            require_text=True,
            require_image=False,
            require_oss=False,
        )

        self.assertTrue(any(
            issue["area"] == "text_fallback_api" and "must be" in issue["message"]
            for issue in issues
        ))

    def test_visual_description_model_override_does_not_change_image_generation_model(self) -> None:
        """视觉描述模型覆盖不得污染独立的图片生成模型配置。"""

        config = {
            "AIHUB_VISION_PRIMARY_MODEL": "gpt-5.6-sol",
            "AIHUB_VISION_FALLBACK_MODEL": "gpt-5.5",
            "AIHUB_IMAGE_MODEL": "gpt-image-2",
        }
        self.assertEqual(vision_description_models(config), ("gpt-5.6-sol", "gpt-5.5"))
        self.assertEqual(image_generation.build_image_payload(config, "prompt", [])[
            "tools"
        ][0]["model"], "gpt-image-2")

    def test_image_prompt_uses_seed_title_not_optimized_listing(self) -> None:
        template = IMAGE_PROMPT.read_text(encoding="utf-8-sig")
        seed = extract_seed_content(SEED_TXT.read_text(encoding="utf-8-sig"))
        prompt = image_generation.image_prompt("卖点 / 功能图", seed["title"], template)
        self.assertIn(seed["title"], prompt)
        self.assertNotIn("Optimized replacement title", prompt)

    def test_image_modules_exclude_unverified_competitor_claims(self) -> None:
        modules = image_generation.load_image_modules(IMAGE_MODULES_CONFIG)
        descriptions = "\n".join(module["brief"] for module in modules)
        self.assertIn("不虚构竞品", descriptions)
        self.assertIn("当前商品事实", descriptions)
        self.assertIn("未知规格不估算", descriptions)

    def test_empty_product_facts_remain_empty(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "facts.json"
            path.write_text('{"spu":"","skus":[]}', encoding="utf-8")
            facts = load_product_facts(path)
        self.assertEqual(facts["spu"], "")
        self.assertEqual(facts["skus"], [])

    def test_core_phrase_is_derived_for_an_arbitrary_product(self) -> None:
        title = "Northwind Insulated Travel Bottle, Stainless Steel Drinkware"
        self.assertEqual(pipeline_search.extract_core_phrase(title), "travel bottle")

    def test_search_qualifiers_are_derived_from_the_current_title(self) -> None:
        queries = pipeline_search.build_search_queries(
            "travel bottle", "Northwind Travel Bottle, Stainless Steel Drinkware"
        )
        self.assertIn("travel bottle stainless steel drinkware", queries)
        self.assertTrue(all("best seller" not in query for query in queries))

    def test_strict_relevance_requires_all_core_tokens(self) -> None:
        self.assertTrue(pipeline_search.strict_relevance({"title": "Insulated Travel Bottle"}, "travel bottle"))
        self.assertFalse(pipeline_search.strict_relevance({"title": "Travel Organizer"}, "travel bottle"))
        self.assertFalse(pipeline_search.strict_relevance({"title": "Glass Bottle"}, "travel bottle"))
        self.assertTrue(pipeline_search.strict_relevance({"title": "Sci-Fi Turret Model"}, "sci fi turret"))
        self.assertTrue(pipeline_search.strict_relevance({"title": "Sci Fi Turret Model"}, "sci-fi turret"))

    def test_strict_relevance_rejects_digital_only_result(self) -> None:
        item = {"title": "Travel Bottle STL File Digital Download"}
        self.assertFalse(pipeline_search.strict_relevance(item, "travel bottle"))
        self.assertTrue(pipeline_search.strict_relevance(item, "travel bottle", seed_is_digital=True))

    def test_browser_fallback_threshold(self) -> None:
        self.assertTrue(pipeline_search.needs_browser_fallback(9))
        self.assertFalse(pipeline_search.needs_browser_fallback(10))

    def test_es_connection_failure_is_not_reported_as_empty_success(self) -> None:
        with patch.object(pipeline_search, "http_json", side_effect=TimeoutError("ES unavailable")):
            with self.assertRaisesRegex(TimeoutError, "ES unavailable"):
                pipeline_search.fetch_es_candidates("http://example.test/ecom_amazon", "donut figure")

    def test_shared_top_limit_keeps_top10_audit_but_only_exposes_top1_reference(self) -> None:
        """批次保留 Top10 排名审计，但参考下载只能接收最终 Top1。"""

        self.assertEqual(TOP_PRODUCT_COUNT, 10)
        self.assertEqual(pipeline_search.MIN_TOP_COUNT, TOP_PRODUCT_COUNT)
        self.assertEqual(pipeline_ranking.MAX_VISUAL_CANDIDATES, TOP_PRODUCT_COUNT)
        self.assertEqual(MAX_DETAIL_ENRICHMENT_COUNT, TOP_PRODUCT_COUNT)
        ranked = [
            normalize_product({"id": f"item-{index:02d}", "title": "Travel Bottle"})
            for index in range(15)
        ]
        raw = [{"id": item.asin, "title": item.title} for item in ranked]

        with tempfile.TemporaryDirectory() as directory:
            output_dir = Path(directory)
            seed_listing = output_dir / "seed.txt"
            seed_listing.write_text("seed", encoding="utf-8")
            context = SimpleNamespace(
                output_dir=output_dir,
                seed_listing_path=seed_listing,
                image_text_language=ImageTextLanguage.EN,
                seed_images=[],
                service_options=SimpleNamespace(skip_visuals=True, offline=True),
            )
            (output_dir / "relevant_candidates.json").write_text(
                json.dumps(raw), encoding="utf-8",
            )
            with patch.object(
                pipeline_stages,
                "_run_stage",
                side_effect=lambda current, _step, handler: handler(current)[0],
            ), patch("app.seed.extract_seed_content", return_value={"title": "Travel Bottle"}), patch(
                "app.pipeline.ranking.rank_products", return_value=ranked,
            ):
                result = pipeline_stages.rank_candidates(context)

            top = json.loads((output_dir / "top10.json").read_text(encoding="utf-8"))
            reference_pool = json.loads(
                (output_dir / "reference_candidate_pool.json").read_text(encoding="utf-8")
            )

        self.assertEqual(result["top_count"], 10)
        self.assertEqual(len(top), 10)
        self.assertEqual(len(reference_pool), 10)

    def test_detail_navigation_budget_is_shared_across_dispatches(self) -> None:
        """多阶段详情调用共享十次导航预算，已派发失败项不得同轮重试。"""

        records = [
            {"id": f"ITEM-{index:02d}", "url": f"https://example.test/{index}"}
            for index in range(15)
        ]
        budget = pipeline_detail_budget.DetailNavigationBudget(limit=10)

        first = budget.plan(records)
        self.assertEqual(len(first), 10)
        budget.finish(first, {
            "detail_attempted": 6,
            "detail_succeeded": 2,
            "detail_audits": [
                {"id": item["id"], "status": "success" if index < 2 else "timeout"}
                for index, item in enumerate(first[:6])
            ],
        })
        second = budget.plan(records)
        self.assertEqual([item["id"] for item in second], [f"ITEM-{index:02d}" for index in range(10, 14)])
        budget.finish(second, {
            "detail_attempted_count": 4,
            "detail_succeeded_count": 3,
            "detail_audits": [{"id": item["id"], "status": "success"} for item in second],
        })

        audit = budget.audit()
        self.assertEqual(audit["detail_attempted"], 10)
        self.assertEqual(audit["detail_succeeded"], 5)
        self.assertEqual(audit["detail_remaining_budget"], 0)
        self.assertEqual(len(audit["attempted_ids"]), 10)
        self.assertTrue({item["id"] for item in first}.isdisjoint({item["id"] for item in second}))

    def test_candidate_collection_does_not_open_detail_pages(self) -> None:
        """搜索阶段只能采集卡片，详情补全必须等到排名阶段确定 Top1。"""

        source = inspect.getsource(pipeline_stages.collect_candidates)
        self.assertNotIn("enrich_details", source)
        self.assertNotIn("products_in=", source)

    def test_rank_stage_defers_details_until_semantic_top1_selection(self) -> None:
        """本地排名不提前补全可能被语义决选替换的商品。"""

        raw = [
            {"id": f"ITEM-{index}", "title": "Travel Bottle", "url": f"https://example.test/{index}"}
            for index in range(3)
        ]
        ranked = [normalize_product(item) for item in raw]
        for index, item in enumerate(ranked):
            item.final_score = 0.9 - index * 0.1
            item._public_rank_score = 0.6 - index * 0.1

        with tempfile.TemporaryDirectory() as directory:
            output_dir = Path(directory)
            seed_listing = output_dir / "seed.txt"
            seed_listing.write_text("seed", encoding="utf-8")
            (output_dir / "relevant_candidates.json").write_text(
                json.dumps(raw), encoding="utf-8",
            )
            context = SimpleNamespace(
                output_dir=output_dir,
                seed_listing_path=seed_listing,
                image_text_language=ImageTextLanguage.EN,
                seed_images=[],
                product_id="product-1",
                service_options=SimpleNamespace(skip_visuals=False, offline=False),
            )
            detail_audit = {
                "detail_requested": 1, "detail_planned": 1,
                "detail_attempted": 1, "detail_succeeded": 1,
            }
            budget_audit = {
                "detail_limit": 1, "detail_requested": 1, "detail_planned": 1,
                "detail_attempted": 1, "detail_succeeded": 1,
                "attempted_ids": ["ITEM-0"], "dispatched_ids": ["ITEM-0"],
                "detail_remaining_budget": 0,
            }

            def enrich(candidate, **_kwargs):
                return {**candidate, "description": "Top1 detail"}, detail_audit, budget_audit, None

            with patch.object(
                pipeline_stages,
                "_run_stage",
                side_effect=lambda current, _step, handler: handler(current)[0],
            ), patch("app.seed.extract_seed_content", return_value={"title": "Travel Bottle"}), patch(
                "app.pipeline.ranking.rank_products", return_value=ranked,
            ), patch("app.pipeline.detail_enrichment.enrich_top1_details", side_effect=enrich) as detail:
                pipeline_stages.rank_candidates(context)

            pool = json.loads(
                (output_dir / "reference_candidate_pool.json").read_text(encoding="utf-8")
            )
            self.assertFalse((output_dir / "detail_navigation_audit.json").exists())

        detail.assert_not_called()
        self.assertEqual(len(pool), min(len(raw), 10))
        self.assertNotIn("description", pool[0])
        self.assertEqual(pool[0]["_public_rank_score"], 0.6)
        self.assertEqual(pool[0]["final_score"], 0.9)

    def test_top1_detail_enrichment_dispatches_exactly_one_candidate(self) -> None:
        """最终排名后只能打开 Top1 详情页，并保留真实详情审计。"""

        candidate = {
            "id": "TOP-1", "title": "Travel Bottle", "url": "https://example.test/top-1",
        }
        enriched = {**candidate, "description": "detail", "detail_status": "success"}
        source_audit = {
            "detail_requested": 1, "detail_planned": 1,
            "detail_attempted": 1, "detail_succeeded": 1,
        }
        with tempfile.TemporaryDirectory() as directory, patch(
            "app.pipeline.detail_enrichment.run_browser_collection", return_value=([enriched], source_audit),
        ) as browser:
            result, audit, budget_audit, error = pipeline_detail_enrichment.enrich_top1_details(
                candidate,
                source="amazon",
                output_dir=Path(directory),
                queries=["travel bottle"],
            )

            detail_input = json.loads(
                (Path(directory) / "top1_detail_input.json").read_text(encoding="utf-8")
            )

        self.assertEqual(result["description"], "detail")
        self.assertEqual(audit, source_audit)
        self.assertIsNone(error)
        self.assertEqual(len(detail_input), 1)
        self.assertEqual(browser.call_args.kwargs["details"], 1)
        self.assertEqual(budget_audit["detail_attempted"], 1)
        self.assertEqual(budget_audit["attempted_ids"], ["TOP-1"])

    def test_visual_ranking_uses_each_candidates_own_public_score(self) -> None:
        """视觉分只能调整各候选自己的公开分，不能串用循环中的其他候选分数。"""

        records = [
            {
                "id": "POPULAR",
                "title": "Insulated Travel Bottle Premium",
                "bought": "1000",
                "rating": 5.0,
                "commentCount": 500,
                "bsr": "#1 in Travel Bottles",
                "designExtension": {"design_pictures": [
                    "https://example.test/popular.jpg", "https://example.test/popular-detail.jpg",
                ]},
            },
            {
                "id": "QUIET",
                "title": "Insulated Travel Bottle Basic",
                "bought": "0",
                "rating": 0.0,
                "commentCount": 0,
                "bsr": "#999 in Travel Bottles",
                "designExtension": {"design_pictures": [
                    "https://example.test/quiet.jpg", "https://example.test/quiet-detail.jpg",
                ]},
            },
        ]
        public_ranked = pipeline_ranking.rank_products(
            [normalize_product(item) for item in records],
            "Insulated Travel Bottle", "travel bottle", [], use_visuals=False,
        )
        public_scores = {item.asin: item.final_score for item in public_ranked}
        self.assertGreater(public_scores["POPULAR"], public_scores["QUIET"])

        with tempfile.TemporaryDirectory() as directory:
            seed_image = Path(directory) / "seed.jpg"
            Image.new("RGB", (32, 32), "white").save(seed_image)
            feature = object()
            with patch("app.pipeline.ranking.extract_image_features", return_value=feature), patch(
                "app.pipeline.ranking.download_image_features", return_value=feature,
            ) as download, patch("app.pipeline.ranking.pairwise_similarity", return_value=0.5):
                visual_ranked = pipeline_ranking.rank_products(
                    [normalize_product(item) for item in records],
                    "Insulated Travel Bottle", "travel bottle", [seed_image], use_visuals=True,
                )

        visual_scores = {item.asin: item.final_score for item in visual_ranked}
        for asin, public_score in public_scores.items():
            self.assertAlmostEqual(visual_scores[asin], 0.4 * public_score + 0.6 * 0.5)
        self.assertGreater(visual_scores["POPULAR"], visual_scores["QUIET"])
        self.assertEqual(
            [call.args[0] for call in download.call_args_list],
            ["https://example.test/popular.jpg", "https://example.test/quiet.jpg"],
        )

    def test_parse_compact_count_supports_chinese_ten_thousands(self) -> None:
        self.assertEqual(parse_compact_count("5万"), 50_000)

    def test_parent_asin_dedupe_keeps_more_complete_record(self) -> None:
        records = [
            {"id": "A000000001", "parent_asin": "P000000001", "title": "Travel Bottle"},
            {"id": "A000000002", "parent_asin": "P000000001", "title": "Travel Bottle", "summary": "Five bullets", "bsr": "#10"},
        ]
        result = pipeline_search.dedupe_products(records)
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["id"], "A000000002")

    def test_image_payload_routes_models_correctly(self) -> None:
        config = {"AIHUB_TEXT_MODEL": "gpt-main", "AIHUB_IMAGE_MODEL": "gpt-image-test"}
        payload = image_generation.build_image_payload(config, "prompt", [])
        self.assertEqual(payload["model"], "gpt-main")
        self.assertEqual(payload["tools"][0]["model"], "gpt-image-test")
        self.assertEqual(payload["tools"][0]["type"], "image_generation")

    def test_text_generation_falls_back_to_independent_image_api_channel(self) -> None:
        config = {
            "AIHUB_BASE_URL": "https://primary.example/v1",
            "AIHUB_API_KEY": "primary-key",
            "AIHUB_TEXT_MODEL": "gpt-primary",
            "AIHUB_TEXT_FALLBACK_MODEL": "gpt-5.6-luna",
            "AIHUB_IMAGE_BASE_URL": "https://alternate.example/v1",
            "AIHUB_IMAGE_API_KEY": "alternate-key",
        }
        seed = {
            "title": "Product Title", "bullets": "One\nTwo\nThree\nFour\nFive",
            "description": "Description", "search_terms": "search terms",
        }
        response = {
            "id": "response-1", "model": "gpt-5.6-luna",
            "output": [{"type": "message", "content": [{
                "type": "output_text",
                "text": '{"title":"Title","bullet_points":["1","2","3","4","5"],"description":"Description","search_terms":"terms"}',
            }]}],
        }
        with patch.object(
            text_generation, "http_json", side_effect=[RuntimeError("HTTP 429"), response],
        ) as request:
            listing, meta = text_generation.optimize_listing(config, seed, "guide", [])
        self.assertEqual(listing["title"], "Title")
        self.assertTrue(meta["ok"])
        self.assertEqual(meta["channel"], "alternate_fallback")
        self.assertEqual(meta["api_host"], "alternate.example")
        self.assertEqual(meta["request_path"], "/v1/responses")
        self.assertEqual(meta["attempts"][0]["api_host"], "primary.example")
        self.assertEqual([item["channel"] for item in meta["attempts"]], ["primary", "alternate_fallback"])
        self.assertEqual(request.call_args_list[0].args[0], "https://primary.example/v1/chat/completions")
        self.assertEqual(request.call_args_list[0].kwargs["api_key"], "primary-key")
        self.assertEqual(request.call_args_list[1].args[0], "https://alternate.example/v1/responses")
        self.assertEqual(request.call_args_list[1].kwargs["api_key"], "alternate-key")
        self.assertEqual(request.call_args_list[1].kwargs["payload"]["model"], "gpt-5.6-luna")

    def test_chinese_copy_prompt_uses_douyin_target_without_amazon_constraints(self) -> None:
        config = {
            "AIHUB_BASE_URL": "https://primary.example/v1",
            "AIHUB_API_KEY": "primary-key",
            "AIHUB_TEXT_MODEL": "gpt-primary",
        }
        response = {
            "id": "response-zh", "model": "gpt-primary",
            "choices": [{"message": {"content": json.dumps({
                "title": "中文商品标题", "bullet_points": ["一", "二", "三", "四", "五"],
                "description": "中文商品描述", "search_terms": "中文 搜索词",
            }, ensure_ascii=False)}}],
        }
        with patch.object(text_generation, "http_json", return_value=response) as request:
            listing, meta = text_generation.optimize_listing(
                config, {"title": "中文商品", "bullets": "", "description": "", "search_terms": ""},
                "guide", [], target_language="zh-CN",
            )
        prompt = request.call_args.kwargs["payload"]["messages"][1]["content"]
        self.assertIn("Douyin/Miaoshou", prompt)
        self.assertIn("Simplified Chinese", prompt)
        self.assertNotIn("Amazon US", prompt)
        self.assertNotIn("30-150 characters", prompt)
        self.assertEqual(listing["title"], "中文商品标题")
        self.assertTrue(meta["ok"])

    def test_generation_contract_retries_fixed_component_colors_without_new_sku(self) -> None:
        config = {
            "AIHUB_BASE_URL": "https://primary.example/v1",
            "AIHUB_API_KEY": "primary-key",
            "AIHUB_TEXT_MODEL": "gpt-primary",
        }
        seed = {
            "title": "A Product With A Long Descriptive English Title",
            "bullets": "One\nTwo\nThree\nFour\nFive",
            "description": "Description", "search_terms": "search terms",
        }
        invalid = '{"title":"A Product With A Long Descriptive English Title","bullet_points":["Choose black or white","2","3","4","5"],"description":"Available colors: black and white","search_terms":"terms","variants":["black","white"]}'
        valid = '{"title":"A Product With A Long Descriptive English Title","bullet_points":["Fixed blue red green yellow composition","2","3","4","5"],"description":"One fixed color combination","search_terms":"terms"}'
        with patch.object(text_generation, "http_json", side_effect=[
            {"id":"bad","choices":[{"message":{"content": invalid}}]},
            {"id":"good","choices":[{"message":{"content": valid}}]},
        ]) as request:
            listing, meta = text_generation.optimize_listing(
                config, seed, "guide", [],
                {"sku_count": 1, "component_colors": ["blue", "red", "green", "yellow"]},
            )
        self.assertEqual(len(request.call_args_list), 2)
        self.assertTrue(meta["contract_valid"])
        self.assertEqual(meta["contract_corrections"], 1)
        self.assertNotIn("variants", listing)

    def test_independent_image_api_prefers_edits_with_references(self) -> None:
        image_buffer = BytesIO()
        Image.new("RGB", (32, 32), "red").save(image_buffer, format="PNG")
        encoded = base64.b64encode(image_buffer.getvalue()).decode("ascii")
        config = {
            "AIHUB_IMAGE_BASE_URL": "https://images.example/v1",
            "AIHUB_IMAGE_API_KEY": "test-key",
            "AIHUB_TEXT_MODEL": "gpt-main",
            "AIHUB_IMAGE_MODEL": "gpt-image-test",
        }
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "result.jpg"
            input_image = Path(directory) / "input.jpg"
            reference = Path(directory) / "reference.jpg"
            Image.new("RGB", (32, 32), "blue").save(input_image)
            Image.new("RGB", (32, 32), "green").save(reference)
            uploaded: list[tuple[str, tuple[int, int]]] = []

            def edits_response(*_args, **kwargs):
                for _field, path in kwargs["files"]:
                    self.assertTrue(path.is_file())
                    with Image.open(path) as uploaded_image:
                        uploaded.append((path.suffix, uploaded_image.size))
                return {"data": [{"b64_json": encoded}]}

            with patch.object(image_generation, "http_multipart_json", side_effect=edits_response) as edits, patch.object(image_generation, "http_json") as json_request:
                result = image_generation.generate_detail_image(
                    config, "prompt", output, [input_image, reference], external_reference_paths=[reference]
                )
            self.assertTrue(result["ok"])
            self.assertEqual(result["route"], "/images/edits")
            self.assertEqual(result["reference_mode"], "input_main_plus_layout_references")
            self.assertEqual(uploaded, [(".jpg", (32, 32)), (".jpg", (32, 32))])
            self.assertTrue(all(not path.exists() for _field, path in edits.call_args.kwargs["files"]))
            self.assertEqual(len(result["upload_audit"]["files"]), 2)
            self.assertTrue(output.is_file())
            json_request.assert_not_called()

    def test_image_generation_rejects_empty_external_references(self) -> None:
        """没有有效外部商品图时不得调用任何生图接口。"""
        config = {
            "AIHUB_IMAGE_BASE_URL": "https://images.example/v1",
            "AIHUB_IMAGE_API_KEY": "test-key",
            "AIHUB_TEXT_MODEL": "gpt-main",
            "AIHUB_IMAGE_MODEL": "gpt-image-test",
        }
        with tempfile.TemporaryDirectory() as directory:
            with patch.object(image_generation, "http_multipart_json") as edits, patch.object(
                image_generation, "http_json",
            ) as json_request:
                result = image_generation.generate_detail_image(
                    config, "prompt", Path(directory) / "result.jpg", [], external_reference_paths=[],
                )
        self.assertFalse(result["ok"])
        self.assertEqual(result["attempts"], 0)
        edits.assert_not_called()
        json_request.assert_not_called()

    def test_non_transient_edits_failure_stops_without_fallback(self) -> None:
        """无法识别为瞬态的错误不重复请求，也不回退 generations/Responses。"""
        config = {
            "AIHUB_IMAGE_BASE_URL": "https://images.example/v1",
            "AIHUB_IMAGE_API_KEY": "test-key",
            "AIHUB_TEXT_MODEL": "gpt-main",
            "AIHUB_IMAGE_MODEL": "gpt-image-test",
        }
        with tempfile.TemporaryDirectory() as directory:
            input_image = Path(directory) / "input.jpg"
            reference = Path(directory) / "reference.jpg"
            Image.new("RGB", (32, 32), "blue").save(input_image)
            Image.new("RGB", (32, 32), "green").save(reference)
            with patch.object(image_generation, "http_multipart_json", side_effect=RuntimeError("upstream down")) as edits, patch.object(
                image_generation, "http_json",
            ) as json_request:
                result = image_generation.generate_detail_image(
                    config, "prompt", Path(directory) / "result.jpg", [input_image, reference],
                    external_reference_paths=[reference],
                )
        self.assertFalse(result["ok"])
        self.assertEqual(result["attempts"], 1)
        self.assertEqual(edits.call_count, 1)
        json_request.assert_not_called()

    def test_generic_image_404_has_actionable_message_and_does_not_retry(self) -> None:
        config = {
            "AIHUB_IMAGE_BASE_URL": "https://images.example/v1",
            "AIHUB_IMAGE_API_KEY": "test-key",
            "AIHUB_TEXT_MODEL": "gpt-main",
            "AIHUB_IMAGE_MODEL": "gpt-image-test",
            "AIHUB_IMAGE_FALLBACK_MODEL": "fallback-image",
        }
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            input_image = root / "input.jpg"
            Image.new("RGB", (32, 32), "blue").save(input_image)
            with patch.object(
                image_generation, "http_multipart_json",
                side_effect=HttpRequestError("resource not found", status_code=404),
            ) as edits, patch.object(image_generation.time, "sleep"):
                result = image_generation.generate_product_main_image(
                    config, "prompt", root / "product-main.jpg", input_image,
                )

        self.assertFalse(result["ok"])
        self.assertEqual(result["attempts"], 1)
        self.assertEqual(result["error_code"], "IMAGE_ENDPOINT_NOT_FOUND")
        self.assertIn("HTTP 404", result["error"])
        self.assertIn("AIHUB_IMAGE_BASE_URL", result["error"])
        self.assertEqual(result["request_url"], "https://images.example/v1/images/edits")
        self.assertEqual(edits.call_count, 1)
        self.assertFalse(result["model_attempts"][0]["transient"])
        self.assertEqual(result["model_attempts"][0]["status_code"], 404)

    def test_image_404_switches_immediately_to_fallback_and_auth_errors_do_not_retry(self) -> None:
        buffer = BytesIO()
        Image.new("RGB", (64, 64), "white").save(buffer, format="PNG")
        success = {"data": [{"b64_json": base64.b64encode(buffer.getvalue()).decode()}]}
        config = {
            "AIHUB_IMAGE_BASE_URL": "https://images.example/v1",
            "AIHUB_IMAGE_API_KEY": "test-key", "AIHUB_TEXT_MODEL": "gpt-main",
            "AIHUB_IMAGE_MODEL": "gpt-image-2.5",
            "AIHUB_IMAGE_FALLBACK_MODEL": "gpt-image-2",
        }
        for failures, models in (
            (1, ["gpt-image-2.5", "gpt-image-2"]),
            (2, ["gpt-image-2.5", "gpt-image-2"]),
        ):
            with self.subTest(failures=failures), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                source = root / "source.jpg"
                Image.new("RGB", (64, 64), "white").save(source)
                progress = []
                with patch.object(image_generation, "http_multipart_json", side_effect=[
                    *[HttpRequestError("channel unavailable", status_code=404, upstream_error_code="channel_unavailable") for _ in range(failures)], success,
                ]) as request, patch.object(image_generation.time, "sleep") as sleep, patch.object(
                    image_generation, "record_image_service_failure",
                ) as record_failure:
                    result = image_generation.generate_product_main_image(
                        config, "prompt", root / "main.jpg", source,
                        request_idempotency_key="stable-task", progress_callback=progress.append,
                    )
                self.assertEqual(result["ok"], failures == 1, result)
                self.assertEqual([call.kwargs["fields"]["model"] for call in request.call_args_list], models)
                if result["ok"]:
                    self.assertEqual(result["image_model"], models[-1])
                else:
                    self.assertEqual(result["error_code"], "IMAGE_MODEL_UNAVAILABLE")
                self.assertEqual(result["attempts"], 2)
                self.assertTrue(any(item.get("state") == "retrying" for item in progress))
                record_failure.assert_not_called()
                sleep.assert_not_called()
                self.assertTrue(all(not item["transient"] for item in result["model_attempts"] if not item["ok"]))
                self.assertNotEqual(request.call_args_list[0].kwargs["idempotency_key"],
                                    request.call_args_list[1].kwargs["idempotency_key"])
        for status in (400, 401, 403):
            with self.subTest(status=status), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                source = root / "source.jpg"
                Image.new("RGB", (64, 64), "white").save(source)
                with patch.object(image_generation, "http_multipart_json", side_effect=HttpRequestError(
                    "request rejected", status_code=status,
                )) as request, patch.object(image_generation.time, "sleep") as sleep:
                    result = image_generation.generate_product_main_image(config, "prompt", root / "main.jpg", source)
                self.assertFalse(result["ok"])
                request.assert_called_once()
                sleep.assert_not_called()

    def test_image_404_fallback_obeys_retry_budget_on_both_api_routes(self) -> None:
        for edits_route in (True, False):
            config = {
                "AIHUB_BASE_URL": "https://images.example/v1", "AIHUB_API_KEY": "test-key",
                "AIHUB_TEXT_MODEL": "gpt-main", "AIHUB_IMAGE_MODEL": "gpt-image-2.5",
                "AIHUB_IMAGE_FALLBACK_MODEL": "gpt-image-2",
            }
            if edits_route:
                config["AIHUB_IMAGE_BASE_URL"] = config["AIHUB_BASE_URL"]
            for retries in (0, 1, 2):
                with self.subTest(edits_route=edits_route, retries=retries), tempfile.TemporaryDirectory() as directory:
                    root = Path(directory)
                    source = root / "source.jpg"
                    Image.new("RGB", (64, 64), "white").save(source)
                    request_name = "http_multipart_json" if edits_route else "http_json"
                    with patch.object(image_generation, request_name, side_effect=HttpRequestError(
                        "channel unavailable", status_code=404, upstream_error_code="channel_unavailable",
                    )) as request, patch.object(image_generation.time, "sleep"):
                        result = image_generation.generate_product_main_image(
                            config, "prompt", root / "main.jpg", source, retries=retries,
                        )
                    self.assertFalse(result["ok"])
                    count = min(retries + 1, 2)
                    self.assertEqual(request.call_count, count)
                    self.assertEqual(result["attempts"], count)
                    self.assertEqual([item["model"] for item in result["model_attempts"]],
                                     ["gpt-image-2.5"] + ["gpt-image-2"] * (count - 1))
                    for call, item in zip(request.call_args_list, result["model_attempts"]):
                        payload = call.kwargs["fields"] if edits_route else call.kwargs["payload"]["tools"][0]
                        self.assertEqual(payload["model"], item["model"])
                        self.assertEqual(call.kwargs["retries"], 0)

    def test_no_image_fallback_retries_timeouts_but_not_404(self) -> None:
        self.assertEqual(image_generation.image_generation_models({"AIHUB_IMAGE_MODEL": "gpt-image-2.5"}),
                         ("gpt-image-2.5",))
        self.assertEqual(image_generation.image_generation_models({
            "AIHUB_IMAGE_MODEL": "custom-image", "AIHUB_IMAGE_FALLBACK_MODEL": "",
        }), ("custom-image",))
        for edits_route in (True, False):
            for error in (HttpRequestError("missing", status_code=404), TimeoutError("timeout")):
                with self.subTest(edits_route=edits_route, error=error), tempfile.TemporaryDirectory() as directory:
                    config = {
                        "AIHUB_BASE_URL": "https://images.example/v1", "AIHUB_API_KEY": "test-key",
                        "AIHUB_TEXT_MODEL": "gpt-main", "AIHUB_IMAGE_MODEL": "custom-image",
                    }
                    if edits_route:
                        config["AIHUB_IMAGE_BASE_URL"] = config["AIHUB_BASE_URL"]
                    root = Path(directory)
                    source = root / "source.jpg"
                    Image.new("RGB", (64, 64), "white").save(source)
                    request_name = "http_multipart_json" if edits_route else "http_json"
                    with patch.object(image_generation, request_name, side_effect=error) as request, patch.object(
                        image_generation.time, "sleep",
                    ):
                        result = image_generation.generate_product_main_image(
                            config, "prompt", root / "main.jpg", source, request_idempotency_key="stable",
                        )
                    self.assertFalse(result["ok"])
                    count = 3 if isinstance(error, TimeoutError) else 1
                    self.assertEqual(result["attempts"], count)
                    self.assertEqual([item["model"] for item in result["model_attempts"]], ["custom-image"] * count)
                    self.assertEqual(request.call_count, count)
                    for call in request.call_args_list:
                        payload = call.kwargs["fields"] if edits_route else call.kwargs["payload"]["tools"][0]
                        self.assertEqual(payload["model"], "custom-image")
                    if isinstance(error, TimeoutError):
                        self.assertEqual({call.kwargs["idempotency_key"] for call in request.call_args_list}, {"stable"})

    def test_original_only_generation_uploads_only_the_input_image(self) -> None:
        """外部图缺失时仍可依照原图生成，输入角色如实记录。"""
        config = {
            "AIHUB_IMAGE_BASE_URL": "https://images.example/v1",
            "AIHUB_IMAGE_API_KEY": "test-key",
            "AIHUB_TEXT_MODEL": "gpt-main",
            "AIHUB_IMAGE_MODEL": "gpt-image-test",
        }
        with tempfile.TemporaryDirectory() as directory:
            input_image = Path(directory) / "input.jpg"
            Image.new("RGB", (32, 32), "blue").save(input_image)
            with patch.object(
                image_generation, "_generate_image_from_references", return_value={"ok": True},
            ) as generate:
                result = image_generation.generate_detail_image(
                    config, "prompt", Path(directory) / "result.jpg", [input_image],
                )
            self.assertEqual(generate.call_args.args[3], [input_image])
            self.assertEqual(generate.call_args.kwargs["reference_mode"], "input_main_only")
        self.assertTrue(result["ok"])

    def test_chinese_detail_images_use_portrait_size_and_three_mib_limit(self) -> None:
        """淘宝和亚马逊中文详情图均固定输出 3:4，且不超过 3 MiB。"""

        options = image_generation.detail_image_generation_options("amazon", "zh-CN")
        self.assertEqual(options["output_size"], (960, 1280))
        self.assertEqual(options["request_size"], "1024x1536")
        self.assertEqual(options["max_output_bytes"], 3 * 1024 * 1024)
        self.assertEqual(
            image_generation.detail_image_generation_options("taobao", "zh-CN"),
            options,
        )
        image_buffer = BytesIO()
        Image.new("RGB", (32, 32), "blue").save(image_buffer, format="PNG")
        encoded = base64.b64encode(image_buffer.getvalue()).decode("ascii")
        config = {
            "AIHUB_IMAGE_BASE_URL": "https://images.example/v1",
            "AIHUB_IMAGE_API_KEY": "test-key",
            "AIHUB_TEXT_MODEL": "gpt-main",
            "AIHUB_IMAGE_MODEL": "gpt-image-test",
        }
        with tempfile.TemporaryDirectory() as directory:
            input_image = Path(directory) / "input.jpg"
            reference = Path(directory) / "reference.jpg"
            output = Path(directory) / "detail.jpg"
            Image.new("RGB", (32, 32), "blue").save(input_image)
            Image.new("RGB", (32, 32), "white").save(reference)
            with patch.object(
                image_generation,
                "http_multipart_json",
                return_value={"data": [{"b64_json": encoded}]},
            ) as request:
                result = image_generation.generate_detail_image(
                    config, "prompt", output, [input_image, reference],
                    external_reference_paths=[reference], **options,
                )
        self.assertTrue(result["ok"])
        self.assertEqual((result["width"], result["height"]), (960, 1280))
        self.assertLess(result["file_size_bytes"], 3 * 1024 * 1024)
        self.assertEqual(request.call_args.kwargs["fields"]["size"], "1024x1536")

    def test_web_batch_stage_forwards_language_detail_options(self) -> None:
        """Web 批次阶段必须把中文 3:4 选项传给生图层。"""

        stage_source = inspect.getsource(pipeline_stages.generate_images)
        self.assertIn(
            "detail_image_generation_options(route.source, current.image_text_language)",
            stage_source,
        )
        self.assertIn("**detail_options", stage_source)

    def test_product_main_image_uses_only_uploaded_input(self) -> None:
        """独立商品主图请求只能上传用户输入图，并用白色适配非标准尺寸输出。"""

        image_buffer = BytesIO()
        generated = Image.new("RGB", (320, 160), "white")
        ImageDraw.Draw(generated).rectangle((80, 40, 239, 119), fill="red")
        generated.save(image_buffer, format="PNG")
        encoded = base64.b64encode(image_buffer.getvalue()).decode("ascii")
        config = {
            "AIHUB_IMAGE_BASE_URL": "https://images.example/v1",
            "AIHUB_IMAGE_API_KEY": "test-key",
            "AIHUB_TEXT_MODEL": "gpt-main",
            "AIHUB_IMAGE_MODEL": "gpt-image-test",
        }
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            input_image = root / "input.jpg"
            unrelated_reference = root / "downloaded-reference.jpg"
            output = root / "product-main.jpg"
            Image.new("RGB", (32, 32), "blue").save(input_image)
            Image.new("RGB", (32, 32), "green").save(unrelated_reference)
            uploaded_paths: list[Path] = []

            def edits_response(*_args, **kwargs):
                uploaded_paths.extend(path for _field, path in kwargs["files"])
                self.assertTrue(all(path.is_file() for path in uploaded_paths))
                return {"data": [{"b64_json": encoded}]}

            with patch.object(
                image_generation, "http_multipart_json", side_effect=edits_response,
            ) as edits:
                result = image_generation.generate_product_main_image(
                    config, "prompt", output, input_image,
                    request_idempotency_key="stable-product-slot",
                )

            self.assertTrue(result["ok"])
            self.assertEqual(result["reference_mode"], "input_main_only")
            self.assertEqual(len(edits.call_args.kwargs["files"]), 1)
            self.assertEqual(edits.call_args.kwargs["files"][0][0], "image[]")
            self.assertNotEqual(edits.call_args.kwargs["files"][0][1], input_image)
            self.assertEqual(edits.call_args.kwargs["files"][0][1].suffix, ".jpg")
            self.assertEqual(edits.call_args.kwargs["fields"]["size"], "1024x1024")
            self.assertEqual(edits.call_args.kwargs["timeout"], image_generation.IMAGE_EDIT_TIMEOUT_SECONDS)
            self.assertEqual(edits.call_args.kwargs["idempotency_key"], "stable-product-slot")
            self.assertNotIn(unrelated_reference, [item[1] for item in edits.call_args.kwargs["files"]])
            self.assertTrue(all(not path.exists() for path in uploaded_paths))
            with Image.open(output) as generated:
                self.assertEqual(generated.size, image_generation.PRODUCT_MAIN_OUTPUT_SIZE)
                self.assertEqual(generated.getpixel((0, 0)), (255, 255, 255))
            self.assertLess(output.stat().st_size, image_generation.PRODUCT_MAIN_MAX_BYTES)

    def test_product_main_image_flattens_transparency_to_white_at_exact_output_size(self) -> None:
        """服务端返回的透明主图即使正好 480x480，也必须合成到白底。"""

        image_buffer = BytesIO()
        generated = Image.new("RGBA", image_generation.PRODUCT_MAIN_OUTPUT_SIZE, (0, 0, 0, 0))
        ImageDraw.Draw(generated).rectangle((120, 120, 359, 359), fill=(40, 60, 80, 255))
        generated.save(image_buffer, format="PNG")
        encoded = base64.b64encode(image_buffer.getvalue()).decode("ascii")
        config = {
            "AIHUB_IMAGE_BASE_URL": "https://images.example/v1",
            "AIHUB_IMAGE_API_KEY": "test-key",
            "AIHUB_TEXT_MODEL": "gpt-main",
            "AIHUB_IMAGE_MODEL": "gpt-image-test",
        }
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            input_image = root / "input.jpg"
            output = root / "product-main.jpg"
            Image.new("RGB", (32, 32), "blue").save(input_image)
            with patch.object(
                image_generation, "http_multipart_json",
                return_value={"data": [{"b64_json": encoded}]},
            ):
                result = image_generation.generate_product_main_image(
                    config, "prompt", output, input_image,
                )

            self.assertTrue(result["ok"])
            with Image.open(output) as saved:
                self.assertEqual(saved.size, image_generation.PRODUCT_MAIN_OUTPUT_SIZE)
                self.assertEqual(saved.getpixel((0, 0)), (255, 255, 255))
                self.assertLessEqual(
                    sum(abs(actual - expected) for actual, expected in zip(
                        saved.getpixel((240, 240)), (40, 60, 80),
                    )),
                    4,
                )

    def test_transient_image_503_waits_before_second_attempt(self) -> None:
        """图片服务 503 时遵守 Retry-After，再进行本轮唯一一次重试。"""

        image_buffer = BytesIO()
        generated = Image.new("RGB", (320, 320), "white")
        ImageDraw.Draw(generated).rectangle((80, 80, 239, 239), fill="red")
        generated.save(image_buffer, format="PNG")
        encoded = base64.b64encode(image_buffer.getvalue()).decode("ascii")
        config = {
            "AIHUB_IMAGE_BASE_URL": "https://images.example/v1",
            "AIHUB_IMAGE_API_KEY": "test-key",
            "AIHUB_TEXT_MODEL": "gpt-main",
            "AIHUB_IMAGE_MODEL": "gpt-image-test",
        }
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            input_image = root / "input.jpg"
            output = root / "product-main.jpg"
            Image.new("RGB", (32, 32), "blue").save(input_image)
            with patch.object(
                image_generation,
                "http_multipart_json",
                side_effect=[
                    HttpRequestError("HTTP 503", status_code=503, retry_after=7),
                    {"data": [{"b64_json": encoded}]},
                ],
            ) as edits, patch.object(image_generation.time, "sleep") as sleep:
                result = image_generation.generate_product_main_image(
                    config, "prompt", output, input_image,
                    request_idempotency_key="stable-product-slot",
                )

        self.assertTrue(result["ok"])
        self.assertEqual(result["attempts"], 2)
        self.assertEqual(edits.call_count, 2)
        self.assertEqual(
            len({call.kwargs["idempotency_key"] for call in edits.call_args_list}), 1,
        )
        self.assertEqual(edits.call_args.kwargs["idempotency_key"], "stable-product-slot")
        sleep.assert_called_once_with(7)

    def test_transient_image_503_uses_bounded_default_delay(self) -> None:
        """503 未给等待时间时使用有限指数退避，最多发起三次请求。"""

        config = {
            "AIHUB_IMAGE_BASE_URL": "https://images.example/v1",
            "AIHUB_IMAGE_API_KEY": "test-key",
            "AIHUB_TEXT_MODEL": "gpt-main",
            "AIHUB_IMAGE_MODEL": "gpt-image-test",
        }
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            input_image = root / "input.jpg"
            Image.new("RGB", (32, 32), "blue").save(input_image)
            with patch.object(
                image_generation,
                "http_multipart_json",
                side_effect=[
                    HttpRequestError("HTTP 503", status_code=503),
                    HttpRequestError("HTTP 503", status_code=503),
                    HttpRequestError("HTTP 503", status_code=503),
                ],
            ) as edits, patch.object(image_generation.time, "sleep") as sleep:
                result = image_generation.generate_product_main_image(
                    config, "prompt", root / "product-main.jpg", input_image,
                )

        self.assertFalse(result["ok"])
        self.assertEqual(result["attempts"], 3)
        self.assertEqual(edits.call_count, 3)
        delays = [call.args[0] for call in sleep.call_args_list]
        self.assertEqual(len(delays), 2)
        self.assertTrue(4.0 <= delays[0] <= 6.0)
        self.assertTrue(8.0 <= delays[1] <= 12.0)
        self.assertEqual(
            image_generation._image_retry_delay(
                HttpRequestError("HTTP 503", status_code=503, retry_after=120), 1,
            ),
            image_generation.IMAGE_TRANSIENT_RETRY_MAX_DELAY,
        )

    def test_product_main_prompt_has_three_minimal_white_sections(self) -> None:
        """新主图提示词必须固定三段白底构图，并让可见文案跟随任务语言。"""

        plain = image_generation.plain_product_main_image_prompt("太空火箭", "桌面摆件")
        chinese = image_generation.product_main_image_prompt("创意桌面摆件", "太空火箭摆件", "桌面装饰", "zh-CN")
        english = image_generation.product_main_image_prompt("Rocket decor", "Space rocket", "Desk decoration", "en")
        for marker in ("顶部", "主要构成颜色", "中间区域至少占画面 80%", "背景限定为纯白色", "底部"):
            self.assertIn(marker, chinese)
        self.assertIn("整张画布必须是纯白色背景", plain)
        self.assertIn("不得出现文字", plain)
        self.assertIn("唯一视觉依据", chinese)
        self.assertIn("所有可见文案必须使用简体中文", chinese)
        self.assertIn("顶部商品标题（固定原样使用，不得改写或与名称互换）：3D打印创意模型", chinese)
        self.assertIn("All visible copy must be in English", english)

    def test_local_miaoshou_main_images_have_exact_contract_and_product_color(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.png"
            Image.new("RGB", (300, 180), "white").save(source)
            with Image.open(source) as opened:
                pixels = opened.copy()
            for x in range(75, 225):
                for y in range(25, 165):
                    pixels.putpixel((x, y), (20, 90, 190))
            pixels.save(source)
            plain = image_generation.generate_local_product_main_image(
                root / "plain.jpg", source, slot=image_generation.PRODUCT_MAIN_PLAIN_SLOT,
            )
            text = image_generation.generate_local_product_main_image(
                root / "text.jpg", source, slot=image_generation.PRODUCT_MAIN_TEXT_SLOT,
                product_title="创意桌面摆件", product_name="太空火箭摆件",
            )
        self.assertTrue(plain["ok"])
        self.assertTrue(text["ok"])
        self.assertEqual((plain["width"], plain["height"]), (480, 480))
        self.assertEqual(text["generation_method"], "local_miaoshou_main")
        self.assertEqual(text["rendered_title"], "3D打印创意模型")
        self.assertEqual(text["attempts"], 0)
        self.assertRegex(text["dominant_color"], r"^#[0-9A-F]{6}$")
        self.assertLess(plain["file_size_bytes"], image_generation.PRODUCT_MAIN_MAX_BYTES)
        self.assertLess(text["file_size_bytes"], image_generation.PRODUCT_MAIN_MAX_BYTES)

    def test_image_timeout_retries_fallback_then_primary_with_same_primary_key(self) -> None:
        image_buffer = BytesIO()
        Image.new("RGB", (32, 32), "red").save(image_buffer, format="PNG")
        encoded = base64.b64encode(image_buffer.getvalue()).decode("ascii")
        config = {
            "AIHUB_IMAGE_BASE_URL": "https://images.example/v1",
            "AIHUB_IMAGE_API_KEY": "test-key", "AIHUB_TEXT_MODEL": "gpt-main",
            "AIHUB_IMAGE_MODEL": "gpt-image-2.5",
            "AIHUB_IMAGE_FALLBACK_MODEL": "gpt-image-2",
        }
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.jpg"
            reference = root / "reference.jpg"
            Image.new("RGB", (32, 32), "blue").save(source)
            Image.new("RGB", (32, 32), "white").save(reference)
            with patch.object(image_generation, "http_multipart_json", side_effect=[
                HttpRequestError("read timed out"),
                HttpRequestError("read timed out"),
                {"data": [{"b64_json": encoded}]},
            ]) as request, patch.object(image_generation.time, "sleep"):
                result = image_generation.generate_detail_image(
                    config, "prompt", root / "detail.jpg", [source, reference],
                    external_reference_paths=[reference],
                )
        self.assertTrue(result["ok"])
        self.assertEqual(result["attempts"], 3)
        self.assertEqual([call.kwargs["fields"]["model"] for call in request.call_args_list], [
            "gpt-image-2.5", "gpt-image-2", "gpt-image-2.5",
        ])
        self.assertEqual(result["image_model"], "gpt-image-2.5")
        self.assertEqual([item["model"] for item in result["model_attempts"]], [
            "gpt-image-2.5", "gpt-image-2", "gpt-image-2.5",
        ])
        self.assertEqual(request.call_args_list[0].kwargs["idempotency_key"], request.call_args_list[2].kwargs["idempotency_key"])
        self.assertNotEqual(request.call_args_list[0].kwargs["idempotency_key"], request.call_args_list[1].kwargs["idempotency_key"])

    def test_all_image_timeouts_return_to_primary_within_retry_budget(self) -> None:
        config = {
            "AIHUB_IMAGE_BASE_URL": "https://images.example/v1",
            "AIHUB_IMAGE_API_KEY": "test-key", "AIHUB_TEXT_MODEL": "gpt-main",
            "AIHUB_IMAGE_MODEL": "gpt-image-2.5",
            "AIHUB_IMAGE_FALLBACK_MODEL": "gpt-image-2",
        }
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.jpg"
            reference = root / "reference.jpg"
            Image.new("RGB", (32, 32), "blue").save(source)
            Image.new("RGB", (32, 32), "white").save(reference)
            with patch.object(
                image_generation, "http_multipart_json",
                side_effect=HttpRequestError("read timed out"),
            ) as request, patch.object(image_generation.time, "sleep"):
                result = image_generation.generate_detail_image(
                    config, "prompt", root / "detail.jpg", [source, reference],
                    external_reference_paths=[reference],
                )
        self.assertFalse(result["ok"])
        self.assertEqual(result["attempts"], 3)
        self.assertEqual([call.kwargs["fields"]["model"] for call in request.call_args_list], [
            "gpt-image-2.5", "gpt-image-2", "gpt-image-2.5",
        ])

    def test_mixed_image_timeout_and_404_switch_only_when_primary_unavailable(self) -> None:
        buffer = BytesIO()
        Image.new("RGB", (64, 64), "white").save(buffer, format="PNG")
        encoded = base64.b64encode(buffer.getvalue()).decode()
        for edits_route in (True, False):
            config = {
                "AIHUB_BASE_URL": "https://images.example/v1", "AIHUB_API_KEY": "test-key",
                "AIHUB_TEXT_MODEL": "gpt-main", "AIHUB_IMAGE_MODEL": "gpt-image-2.5",
                "AIHUB_IMAGE_FALLBACK_MODEL": "gpt-image-2",
            }
            if edits_route:
                config["AIHUB_IMAGE_BASE_URL"] = config["AIHUB_BASE_URL"]
            success = ({"data": [{"b64_json": encoded}]} if edits_route else
                       {"output": [{"type": "image_generation_call", "result": encoded}]})
            scenarios = (
                ([HttpRequestError("missing channel", status_code=404, upstream_error_code="channel_unavailable"), TimeoutError("timed out")],
                 ["gpt-image-2.5", "gpt-image-2", "gpt-image-2"], True),
                ([TimeoutError("timed out"), HttpRequestError("missing channel", status_code=404, upstream_error_code="channel_unavailable")],
                 ["gpt-image-2.5", "gpt-image-2"], False),
                ([TimeoutError("timed out"), TimeoutError("timed out")],
                 ["gpt-image-2.5", "gpt-image-2", "gpt-image-2.5"], True),
            )
            for errors, models, ok in scenarios:
                with self.subTest(edits_route=edits_route, models=models, errors=errors), tempfile.TemporaryDirectory() as directory:
                    root = Path(directory)
                    source = root / "source.jpg"
                    Image.new("RGB", (64, 64), "white").save(source)
                    request_name = "http_multipart_json" if edits_route else "http_json"
                    with patch.object(image_generation, request_name, side_effect=[
                        *errors, success,
                    ]) as request, patch.object(image_generation.time, "sleep"):
                        result = image_generation.generate_product_main_image(
                            config, "prompt", root / "main.jpg", source,
                            request_idempotency_key="stable-task",
                        )
                    self.assertEqual(result["ok"], ok, result)
                    self.assertEqual(result["attempts"], len(models))
                    for call, model in zip(request.call_args_list, models):
                        payload = call.kwargs["fields"] if edits_route else call.kwargs["payload"]["tools"][0]
                        self.assertEqual(payload["model"], model)
                    self.assertEqual([item["model"] for item in result["model_attempts"]], models)
                    if not ok:
                        self.assertEqual(result["error_code"], "IMAGE_MODEL_UNAVAILABLE")
                    elif models[-1] == "gpt-image-2.5":
                        self.assertEqual(request.call_args_list[0].kwargs["idempotency_key"],
                                         request.call_args_list[2].kwargs["idempotency_key"])
                    else:
                        self.assertEqual(request.call_args_list[1].kwargs["idempotency_key"],
                                         request.call_args_list[2].kwargs["idempotency_key"])

    def test_excel_mapping_uses_local_paths_and_listing(self) -> None:
        listing = {
            "title": "A Valid Generic Product Title",
            "bullet_points": ["One", "Two", "Three", "Four", "Five"],
            "description": "Description",
        }
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "result.xlsx"
            local_image = str(Path(directory) / "detail.jpg")
            write_import_draft(target, listing, [{"ok": True, "output": local_image}])
            workbook = load_workbook(target, read_only=True, data_only=False)
            sheet = workbook["0"]
            self.assertEqual(sheet.cell(3, 2).value, listing["title"])
            self.assertIn("One", sheet.cell(3, 19).value)
            self.assertEqual(sheet.cell(3, 17).value, local_image)
            workbook.close()

    def test_import_draft_clears_template_examples_and_blocks_missing_facts(self) -> None:
        """Example values in the supplied template must never leak into a new import."""

        listing = {"title": "Generic Product Title", "bullet_points": ["One"] * 5, "description": "Description"}
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "result.xlsx"
            audit = write_import_draft(target, listing, [], facts={"dangerous_goods_code": 1, "skus": []})
            self.assertEqual(audit["rows"], 1)
            workbook = load_workbook(target, read_only=True, data_only=False)
            sheet = workbook["0"]
            self.assertIsNone(sheet.cell(3, 1).value)
            self.assertIsNone(sheet.cell(4, 1).value)
            self.assertFalse(audit["import_ready"])
            self.assertTrue(any("sku" in blocker for blocker in audit["blockers"]))
            workbook.close()

    def test_legacy_excel_validates_all_spec_image_urls(self) -> None:
        """旧导出路径的三个规格图片栏都必须执行 HTTPS 校验。"""

        row = {
            "spec_1_image": "http://cdn.example/spec-1.jpg",
            "spec_2_image": "local-spec-2.jpg",
            "spec_3_image": "ftp://cdn.example/spec-3.jpg",
        }
        blockers = _validate_row(row, [], public_assets=True)
        self.assertEqual(
            blockers,
            [
                "spec_1_image:https_required",
                "spec_2_image:https_required",
                "spec_3_image:https_required",
            ],
        )

    def test_legacy_excel_does_not_promote_detail_image_to_main(self) -> None:
        """缺少明确主图时，轮播首张和无角色 main 对象都不能顶替主图。"""

        detail_url = "https://cdn.example/detail.jpg"
        assets = _asset_values([], {
            "aggregated_main": "",
            "main": {"ok": True, "public_url": detail_url},
            "detail_images": [detail_url],
        })

        self.assertEqual(assets["main"], "")
        self.assertEqual(assets["details"], [detail_url])

    def test_legacy_excel_accepts_explicit_main_role_fallback(self) -> None:
        """聚合字段缺失时，只允许明确 role=main 的上传对象提供主图。"""

        main_url = "https://cdn.example/main.jpg"
        assets = _asset_values([], {
            "aggregated_main": "",
            "main": {"ok": True, "role": "main", "public_url": main_url},
            "detail_images": [],
        })

        self.assertEqual(assets["main"], main_url)

    def test_legacy_excel_ignores_stale_aggregated_main_without_main_role(self) -> None:
        """旧缓存中的 aggregated_main 不得覆盖可追溯的 role=main 资产。"""

        stale_detail = "https://cdn.example/stale-white-detail.jpg"
        explicit_main = "https://cdn.example/explicit-main.jpg"
        assets = _asset_values([], {
            "public_access_complete": True,
            "aggregated_main": stale_detail,
            "main": {"ok": True, "role": "main", "public_url": explicit_main},
            "detail_images": [stale_detail, explicit_main, explicit_main],
            "all_input_assets": [
                {"ok": True, "role": "detail", "public_url": stale_detail},
                {"ok": True, "role": "main", "public_url": explicit_main},
            ],
        })

        self.assertEqual(assets["main"], explicit_main)
        self.assertEqual(assets["details"], [explicit_main, stale_detail])

    def test_legacy_excel_uses_inline_sku_image_only_when_selected(self) -> None:
        """资产映射缺失时只为显式勾选的 SKU 使用行内图片。"""

        listing = {"title": "Generic Product", "bullet_points": [], "description": "Description"}
        facts = {
            "spu": "SPU-1", "category_id": "100", "weight_kg": 1,
            "product_dimensions_cm": "1x2x3", "brand_id": "200", "dangerous_goods_code": 0,
            "skus": [
                {
                    "id": "sku-selected", "sku": "SKU-SELECTED", "price": 10, "inventory": 1,
                    "spec_1": "  ", "spec_2": "\t", "spec_3": "\n",
                    "spec_1_image": "https://cdn.example/spec-1.jpg",
                    "spec_2_image": "https://cdn.example/spec-2.jpg",
                    "spec_3_image": "https://cdn.example/spec-3.jpg",
                    "upload_sku_image": True, "sku_image": "https://cdn.example/selected.jpg",
                },
                {
                    "id": "sku-default", "sku": "SKU-DEFAULT", "price": 11, "inventory": 2,
                    "upload_sku_image": False, "sku_image": "https://cdn.example/must-not-export.jpg",
                },
            ],
        }
        asset_bundle = {
            "public_access_complete": True,
            "aggregated_main": "https://cdn.example/main.jpg",
            "main": {
                "ok": True, "role": "main",
                "public_url": "https://cdn.example/main.jpg",
            },
            "detail_images": ["https://cdn.example/detail.jpg"],
            "input_assets": [],
        }
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "result.xlsx"
            audit = write_import_draft(
                target, listing, [], facts=facts, asset_bundle=asset_bundle,
            )
            workbook = load_workbook(target, read_only=True, data_only=False)
            sheet = workbook["0"]
            selected = [sheet.cell(3, column).value for column in (8, 10, 12, 14)]
            default_sku_image = sheet.cell(4, 14).value
            workbook.close()

        self.assertTrue(audit["import_ready"])
        self.assertEqual(selected, [None, None, None, "https://cdn.example/selected.jpg"])
        self.assertIsNone(default_sku_image)

    def test_product_context_refreshes_facts_and_keeps_seed_text(self) -> None:
        """重复构建上下文时刷新业务事实，但保留首次固化的 seed 文本。"""

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            sku = ProductDraft().skus[0]
            sku.sku.value = "SKU-OLD"
            sku.spec_1.value = "color:Black"
            product = ProductDraft(skus=[sku], assets=[InputAsset(
                role=AssetRole.SPEC_1_IMAGE, sku_id=sku.id, path=str(root / "spec.png"),
                filename="spec.png", mime_type="image/png", width=16, height=16, sha256="a" * 64,
            )])
            product.listing.english_title.value = "Original Title"
            first = context_from_product(product, root / "output")
            original_seed = first.seed_listing_path.read_text(encoding="utf-8")
            self.assertEqual([asset.role for asset in first.input_assets], ["spec_1_image"])

            product.listing.english_title.value = "Optimized Title"
            sku.sku.value = "SKU-NEW"
            sku.spec_1.value = " \t "
            refreshed = context_from_product(product, root / "output")
            facts = json.loads(refreshed.product_facts_path.read_text(encoding="utf-8"))
            refreshed_seed = refreshed.seed_listing_path.read_text(encoding="utf-8")

        self.assertEqual(facts["skus"][0]["sku"], "SKU-NEW")
        self.assertEqual(facts["skus"][0]["spec_1"], " \t ")
        self.assertEqual(refreshed_seed, original_seed)
        self.assertNotIn("Optimized Title", original_seed)
        self.assertFalse(refreshed.input_assets)

    def test_generation_input_uses_confirmed_form_version_and_preserves_cleared_fields(self) -> None:
        """表单新版本替换旧快照，同版本文案回写和导入原文不能补回确认字段。"""

        product = ProductDraft()
        product.title.value = "Confirmed Product"
        product.listing.english_title.value = "Confirmed Listing Title"
        product.listing.bullet_points[0].value = "Confirmed benefit"
        product.listing.description.value = "Confirmed description"
        product.listing.search_terms.value = "confirmed search"
        product.core_keyword.value = "Old core keyword"
        product.product_length.value = 125
        product.product_width.value = 80
        product.product_height.value = 40
        product.listing.raw_text = "Title: Old Source Title\nLength: 999 mm\nLayer height: 0.20 mm"
        product.form_data["specifications"] = "Old imported dimensions: 999 mm"

        with tempfile.TemporaryDirectory() as directory:
            output_dir = Path(directory) / "output"
            first = context_from_product(product, output_dir)
            initial = json.loads(first.product_facts_path.read_text(encoding="utf-8"))
            seed = first.seed_listing_path.read_text(encoding="utf-8")

            product.title.value = "Optimized Product"
            product.listing.english_title.value = "Optimized Listing Title"
            product.listing.bullet_points[0].value = "Optimized benefit"
            product.product_length.value = 150
            same_version = context_from_product(product, output_dir)
            same_facts = json.loads(same_version.product_facts_path.read_text(encoding="utf-8"))
            self.assertEqual(same_facts["generation_product_copy"], initial["generation_product_copy"])
            self.assertEqual(same_facts["specification_copy"], initial["specification_copy"])
            self.assertEqual(same_version.seed_listing_path.read_text(encoding="utf-8"), seed)
            self.assertEqual(same_facts["product_dimensions_cm"], "15x8x4")

            product.version = 2
            product.title.value = "Current Form Product"
            product.listing.english_title.value = "Current Form Listing"
            product.listing.bullet_points[0].value = "Current form benefit"
            product.listing.search_terms.value = ""
            product.product_length.value = 250
            product.product_width.value = 90
            product.product_height.value = 50
            refreshed = context_from_product(product, output_dir)
            current = json.loads(refreshed.product_facts_path.read_text(encoding="utf-8"))
            self.assertEqual(current["generation_input_version"], 2)
            self.assertEqual(current["image_text_language"], "en")
            self.assertIn("Current Form Listing", current["generation_product_copy"])
            self.assertIn("Current form benefit", current["generation_product_copy"])
            self.assertNotIn("Confirmed Listing Title", current["generation_product_copy"])
            self.assertNotIn("Old core keyword", current["generation_product_copy"])
            self.assertEqual(current["specification_copy"], "商品长度：250 mm\n商品宽度：90 mm\n商品高度：50 mm")
            self.assertEqual(refreshed.seed_listing_path.read_text(encoding="utf-8"), current["generation_product_copy"])

            product.version = 3
            product.title.value = ""
            product.listing.english_title.value = ""
            for bullet in product.listing.bullet_points:
                bullet.value = ""
            product.listing.description.value = ""
            product.product_length.value = None
            product.product_width.value = None
            product.product_height.value = None
            cleared = context_from_product(product, output_dir)
            empty = json.loads(cleared.product_facts_path.read_text(encoding="utf-8"))

        self.assertEqual(empty["specification_copy"], "")
        for old_value in ("Old Source Title", "999", "0.20", "Old core keyword", "Current Form Listing"):
            self.assertNotIn(old_value, empty["generation_product_copy"])
        self.assertNotIn("999", initial["specification_copy"])
        self.assertEqual(initial["specification_copy"], "商品长度：125 mm\n商品宽度：80 mm\n商品高度：40 mm")

    def test_generation_input_refreshes_current_form_when_language_changes(self) -> None:
        """同版本切换图片语言也需按当前表单重建，不复用旧语言的文案或尺寸。"""

        product = ProductDraft()
        product.title.value = "Initial Form Product"
        product.listing.english_title.value = "Initial Form Listing"
        product.product_length.value = 125
        with tempfile.TemporaryDirectory() as directory:
            output_dir = Path(directory) / "output"
            english = context_from_product(product, output_dir, image_text_language="en")
            english_seed = english.seed_listing_path.read_text(encoding="utf-8")

            product.title.value = "当前表单商品"
            product.listing.english_title.value = "Current Form Listing"
            product.product_length.value = 250
            chinese = context_from_product(product, output_dir, image_text_language="zh-CN")
            facts = json.loads(chinese.product_facts_path.read_text(encoding="utf-8"))

            self.assertEqual(facts["generation_input_version"], 1)
            self.assertEqual(facts["image_text_language"], "zh-CN")
            self.assertIn("当前表单商品", facts["generation_product_copy"])
            self.assertNotIn("Initial Form Listing", facts["generation_product_copy"])
            self.assertEqual(facts["specification_copy"], "商品长度：250 mm")
            self.assertEqual(chinese.seed_listing_path.read_text(encoding="utf-8"), facts["generation_product_copy"])
            self.assertNotEqual(chinese.seed_listing_path.read_text(encoding="utf-8"), english_seed)

            product.title.value = "同一运行的优化商品名称"
            product.product_length.value = 500
            repeated = context_from_product(product, output_dir, image_text_language="zh-CN")
            frozen = json.loads(repeated.product_facts_path.read_text(encoding="utf-8"))
            self.assertEqual(frozen["generation_product_copy"], facts["generation_product_copy"])
            self.assertEqual(frozen["specification_copy"], facts["specification_copy"])

    def test_image_stage_prefers_form_snapshot_and_sends_product_dimensions_only_to_slot_four(self) -> None:
        """实际保存的四槽提示词服从确认表单；商品尺寸仅送图四，空快照不回退旧 seed。"""

        product = ProductDraft()
        product.title.value = "Current Form Product"
        product.listing.english_title.value = "Current Form Listing"
        product.product_length.value = 125
        product.product_width.value = 80
        product.product_height.value = 40
        product.component_colors = ["Red", "Blue", "Green", "Yellow"]
        product.listing.raw_text = "Title: Old Source Title\nLength: 999 mm"
        product.form_data["specifications"] = "Old imported dimensions: 999 mm"

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            context = context_from_product(product, root / "output", options=ServiceOptions(offline=True))
            template = root / "template.txt"
            template.write_text("商品事实：{{product_copy}}", encoding="utf-8")
            context.image_prompt_path = template
            context.seed_listing_path.write_text("Title: Stale Seed Title", encoding="utf-8")
            modules = image_generation.load_image_modules(context.image_modules_path)
            with patch("app.config.load_dotenv", return_value={}), patch.object(
                image_generation, "image_prompt", wraps=image_generation.image_prompt,
            ) as prompt_calls:
                pipeline_stages.generate_images(context)

            for module, call in zip(modules, prompt_calls.call_args_list, strict=True):
                prompt = (context.output_dir / "prompts" / f"{module['slot']}.txt").read_text(encoding="utf-8")
                self.assertIn("Current Form Listing", prompt)
                self.assertNotIn("Stale Seed Title", prompt)
                self.assertNotIn("999", prompt)
                self.assertIn("当前商品仅有一个 SKU", prompt)
                self.assertIn("Red、Blue、Green、Yellow", prompt)
                if module["slot"] == "04_dimensions_specs":
                    self.assertIn("商品长度：125 mm", prompt)
                    self.assertIn("商品宽度：80 mm", prompt)
                    self.assertIn("商品高度：40 mm", prompt)
                    self.assertIn("specification_copy", call.kwargs)
                else:
                    self.assertNotIn("商品长度：125 mm", prompt)
                    self.assertNotIn("specification_copy", call.kwargs)

            facts = json.loads(context.product_facts_path.read_text(encoding="utf-8"))
            facts["generation_product_copy"] = ""
            facts["specification_copy"] = ""
            context.product_facts_path.write_text(json.dumps(facts), encoding="utf-8")
            with patch("app.config.load_dotenv", return_value={}):
                pipeline_stages.generate_images(context)
            for module in modules:
                prompt = (context.output_dir / "prompts" / f"{module['slot']}.txt").read_text(encoding="utf-8")
                self.assertNotIn("Stale Seed Title", prompt)
                self.assertNotIn("Current Form Listing", prompt)

            context.product_facts_path.write_text("{}", encoding="utf-8")
            with patch("app.config.load_dotenv", return_value={}):
                pipeline_stages.generate_images(context)
            legacy = (context.output_dir / "prompts" / "04_dimensions_specs.txt").read_text(encoding="utf-8")
            self.assertIn("Stale Seed Title", legacy)

    def test_image_stage_resumes_from_per_slot_checkpoint_after_worker_crash(self) -> None:
        """槽位成功后立即落 checkpoint，重启只生成剩余槽位并使用稳定请求键。"""

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            main = root / "main.jpg"
            reference = root / "reference.jpg"
            Image.new("RGB", (32, 32), "white").save(main)
            Image.new("RGB", (32, 32), "blue").save(reference)
            product = ProductDraft(assets=[
                InputAsset(
                    role=AssetRole.MAIN, path=str(main), filename=main.name,
                    mime_type="image/jpeg", width=32, height=32, sha256="a" * 64,
                ),
                InputAsset(
                    role=AssetRole.STYLE_REFERENCE, path=str(reference), filename=reference.name,
                    mime_type="image/jpeg", width=32, height=32, sha256="b" * 64,
                ),
            ])
            context = context_from_product(product, root / "output")

            def select_references(**_kwargs):
                (context.output_dir / "reference_selection.json").write_text(json.dumps({
                    "selected_sources": [{
                        "candidate_id": "candidate-1", "url": "https://example.test/product",
                        "file": str(reference),
                    }],
                }), encoding="utf-8")
                return [reference]

            first_calls = []

            def crash_after_first(_config, _prompt, output, _references, **kwargs):
                first_calls.append(kwargs["request_idempotency_key"])
                if len(first_calls) == 2:
                    raise RuntimeError("worker crashed")
                output.parent.mkdir(parents=True, exist_ok=True)
                Image.new("RGB", (32, 32), "green").save(output)
                return {"ok": True, "output": str(output.resolve())}

            with patch("app.config.load_dotenv", return_value={}), patch(
                "app.vision.reference_service.ensure_generation_references", side_effect=select_references,
            ), patch.object(image_generation, "generate_detail_image", side_effect=crash_after_first), patch(
                "app.vision.generated_subject.review_generated_feature_subject",
                return_value={"available": True, "passed": True, "confidence": 0.99, "reason": "match"},
            ):
                with self.assertRaisesRegex(RuntimeError, "worker crashed"):
                    pipeline_stages.generate_images(context)

            checkpoint_path = context.output_dir / "manifests" / "generate_images.checkpoint.json"
            checkpoint = json.loads(checkpoint_path.read_text(encoding="utf-8"))
            self.assertEqual(len(checkpoint["images"]), 1)

            resumed_keys = []

            def finish_remaining(_config, _prompt, output, _references, **kwargs):
                resumed_keys.append(kwargs["request_idempotency_key"])
                output.parent.mkdir(parents=True, exist_ok=True)
                Image.new("RGB", (32, 32), "green").save(output)
                return {"ok": True, "output": str(output.resolve())}

            with patch("app.config.load_dotenv", return_value={}), patch(
                "app.vision.reference_service.ensure_generation_references", side_effect=select_references,
            ), patch.object(image_generation, "generate_detail_image", side_effect=finish_remaining) as generate, patch(
                "app.vision.generated_subject.review_generated_feature_subject",
                return_value={"available": True, "passed": True, "confidence": 0.99, "reason": "match"},
            ):
                result = pipeline_stages.generate_images(context)

            self.assertEqual(generate.call_count, 3)
            self.assertEqual(result.data["success_count"], 4)
            self.assertEqual(len(set([first_calls[0], *resumed_keys])), 4)

    def test_oss_upload_uses_sha256_key_and_is_idempotent(self) -> None:
        """A repeated local image must resolve to one stable OSS object key."""

        class FakeBucket:
            def __init__(self) -> None:
                self.objects: set[str] = set()
                self.put_calls = 0

            def object_exists(self, key: str) -> bool:
                return key in self.objects

            def put_object_from_file(self, key: str, path: str, headers: dict) -> SimpleNamespace:
                self.objects.add(key)
                self.put_calls += 1
                return SimpleNamespace(request_id="request", etag="etag")

        bucket = FakeBucket()
        fake_oss2 = SimpleNamespace(Auth=lambda *_: object(), Bucket=lambda *_: bucket)
        config = {
            "OSS_ACCESS_KEY_ID": "id",
            "OSS_ACCESS_KEY_SECRET": "secret",
            "OSS_BUCKET_NAME": "bucket",
            "OSS_ENDPOINT": "oss-cn-beijing.aliyuncs.com",
            "OSS_OBJECT_PREFIX": "products",
        }
        with tempfile.TemporaryDirectory() as directory:
            image_path = Path(directory) / "sample.png"
            Image.new("RGB", (32, 32), "blue").save(image_path)
            with patch.dict(sys.modules, {"oss2": fake_oss2}), patch(
                "app.assets.oss.public_url_reachable", return_value=(True, 200, "")
            ):
                store = OssAssetStore(config)
                first = store.upload(image_path, product_id="sample", role="main")
                second = store.upload(image_path, product_id="sample", role="main")
            self.assertIn(sha256_file(image_path), first["object_key"])
            self.assertEqual(first["object_key"], second["object_key"])
            self.assertEqual(bucket.put_calls, 1)
            self.assertNotIn("secret", str(first))

    def test_pipeline_upload_preserves_input_image_roles(self) -> None:
        class FakeStore:
            def __init__(self, config: dict[str, str]) -> None:
                self.config = config

            def upload(self, path: Path, *, product_id: str, role: str) -> dict:
                return {
                    "ok": True, "local_path": str(path.resolve()), "public_url": f"https://cdn.example/{role}.jpg",
                    "public_reachable": True,
                }

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            paths = []
            for name in (
                "main", "front", "sku", "spec-1", "spec-2", "spec-3",
                "feature", "scene", "detail", "extra",
            ):
                path = root / f"{name}.png"
                Image.new("RGB", (16, 16), "blue").save(path)
                paths.append(path)
            generated = [
                {"ok": True, "output": str(path), "slot": slot}
                for path, slot in zip(paths[6:], ("feature", "scene", "detail", "extra"))
            ]
            input_assets = [
                {"path": str(paths[0]), "role": "main", "position": 0},
                {"path": str(paths[1]), "role": "front", "position": 1},
                {
                    "path": str(paths[2]), "role": "sku", "sku_id": "sku-id",
                    "sku_labels": ["Black"], "position": 2,
                },
                {"path": str(paths[3]), "role": "spec_1_image", "sku_id": "sku-id", "position": 3},
                {"path": str(paths[4]), "role": "spec_2_image", "sku_id": "sku-id", "position": 4},
                {"path": str(paths[5]), "role": "spec_3_image", "sku_id": "sku-id", "position": 5},
            ]
            with patch("app.assets.oss.OssAssetStore", FakeStore):
                result = upload_pipeline_assets({}, paths[0], generated, product_id="product", input_assets=input_assets)
            self.assertTrue(result["upload_complete"])
            self.assertTrue(result["public_access_complete"])
            self.assertEqual(
                [item["role"] for item in result["input_assets"]],
                ["main", "sku", "spec_1_image", "spec_2_image", "spec_3_image"],
            )
            self.assertEqual(result["input_assets"][1]["sku_id"], "sku-id")
            self.assertEqual(result["input_assets"][1]["sku_labels"], ["Black"])
            optional_urls = {
                "https://cdn.example/sku.jpg",
                "https://cdn.example/spec_1_image.jpg",
                "https://cdn.example/spec_2_image.jpg",
                "https://cdn.example/spec_3_image.jpg",
            }
            self.assertTrue(optional_urls.isdisjoint(result["detail_images"]))
            self.assertTrue(optional_urls.isdisjoint(result["banner_images"]))

    def test_pipeline_upload_tags_legacy_seed_as_main(self) -> None:
        """无 input_assets 的兼容上传必须给种子图保留明确主图角色。"""

        class FakeStore:
            def __init__(self, config: dict[str, str]) -> None:
                pass

            def upload(self, path: Path, *, product_id: str, role: str) -> dict:
                return {
                    "ok": True, "local_path": str(path.resolve()),
                    "public_url": "https://cdn.example/main.jpg", "public_reachable": True,
                }

        with tempfile.TemporaryDirectory() as directory:
            seed = Path(directory) / "seed.png"
            Image.new("RGB", (16, 16), "white").save(seed)
            with patch("app.assets.oss.OssAssetStore", FakeStore):
                result = upload_pipeline_assets({}, seed, [], product_id="product")

        self.assertEqual(result["main"]["role"], "main")
        self.assertEqual(result["aggregated_main"], "https://cdn.example/main.jpg")

    def test_pipeline_main_upload_failure_keeps_role_and_no_detail_fallback(self) -> None:
        """主图上传失败时保留角色供审计，生成详情图不得静默顶替主图。"""

        class FakeStore:
            def __init__(self, config: dict[str, str]) -> None:
                pass

            def upload(self, path: Path, *, product_id: str, role: str) -> dict:
                if role == "main":
                    raise RuntimeError("main upload failed")
                return {
                    "ok": True, "local_path": str(path.resolve()),
                    "public_url": "https://cdn.example/detail.jpg", "public_reachable": True,
                }

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            seed = root / "seed.png"
            detail = root / "detail.png"
            Image.new("RGB", (16, 16), "white").save(seed)
            Image.new("RGB", (16, 16), "blue").save(detail)
            with patch("app.assets.oss.OssAssetStore", FakeStore):
                result = upload_pipeline_assets(
                    {}, seed, [{"ok": True, "output": str(detail), "slot": "detail"}],
                    product_id="product",
                )

        self.assertFalse(result["main"]["ok"])
        self.assertEqual(result["main"]["role"], "main")
        self.assertEqual(result["aggregated_main"], "")
        self.assertEqual(result["detail_images"], ["https://cdn.example/detail.jpg"])

    def test_pipeline_legacy_main_failure_is_in_input_audit(self) -> None:
        """历史输入缺少主图且种子图上传失败时，失败记录必须进入输入资产审计。"""

        class FakeStore:
            def __init__(self, config: dict[str, str]) -> None:
                pass

            def upload(self, path: Path, *, product_id: str, role: str) -> dict:
                if role == "main":
                    raise RuntimeError("main upload failed")
                return {
                    "ok": True, "local_path": str(path.resolve()), "role": role,
                    "public_url": "https://cdn.example/detail.jpg", "public_reachable": True,
                }

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            seed = root / "seed.png"
            detail = root / "detail.png"
            Image.new("RGB", (16, 16), "white").save(seed)
            Image.new("RGB", (16, 16), "blue").save(detail)
            with patch("app.assets.oss.OssAssetStore", FakeStore):
                result = upload_pipeline_assets(
                    {}, seed, [], product_id="product",
                    input_assets=[{"path": str(detail), "role": "detail", "position": 0}],
                )

        self.assertFalse(result["upload_complete"])
        self.assertEqual(result["input_assets"][0]["role"], "main")
        self.assertFalse(result["input_assets"][0]["ok"])
        self.assertEqual(result["aggregated_main"], "")
        self.assertEqual(result["detail_images"], ["https://cdn.example/detail.jpg"])

    def test_preflight_validates_services_without_exposing_values(self) -> None:
        """Preflight reports key names and blockers, never credential values."""

        config = {
            "AIHUB_BASE_URL": "https://text.example/v1",
            "AIHUB_API_KEY": "text-secret",
            "AIHUB_TEXT_MODEL": "text-model",
            "AIHUB_IMAGE_BASE_URL": "https://image.example/v1",
            "AIHUB_IMAGE_API_KEY": "image-secret",
            "AIHUB_IMAGE_MODEL": "image-model",
            "OSS_ACCESS_KEY_ID": "id",
            "OSS_ACCESS_KEY_SECRET": "oss-secret",
            "OSS_BUCKET_NAME": "bucket",
            "OSS_ENDPOINT": "oss-cn-beijing.aliyuncs.com",
        }
        issues = validate_startup(config, require_text=True, require_image=True, require_oss=True)
        serialized = str(issues)
        self.assertFalse(any(item["level"] == "error" for item in issues))
        self.assertNotIn("text-secret", serialized)
        self.assertNotIn("image-secret", serialized)
        self.assertNotIn("oss-secret", serialized)

if __name__ == "__main__":
    unittest.main()
