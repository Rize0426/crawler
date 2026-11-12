from __future__ import annotations

import json
import itertools
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
from pathlib import Path
from unittest.mock import patch

from app.generation.detail_content import (
    DETAIL_SLOTS, detail_sources_from_fields, normalize_content_plan, prepare_detail_content_plan,
)
from app.generation.images import image_prompt, load_image_modules
from app.generation.rate_limit import ImageGenerationCancelled
from app.paths import IMAGE_MODULES_CONFIG


class DetailContentTests(unittest.TestCase):
    def test_amazon_listing_populates_detail_sources_and_freezes_confirmed_version(self):
        from app.domain.contracts import ProductDraft
        from app.pipeline.context import context_from_product

        product = ProductDraft()
        product.listing.english_title.value = "Bunny desktop organizer"
        product.listing.bullet_points[0].value = "Rounded shell with bunny ears."
        product.listing.bullet_points[1].value = "Drawer storage for stationery."
        product.listing.description.value = "A removable drawer holds small desk items."
        product.listing.raw_text = "Old source: hidden joints and print instructions"
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            context = context_from_product(product, root)
            initial = json.loads(context.product_facts_path.read_text(encoding="utf-8"))
            for source in initial["detail_facts"].values():
                self.assertIn("Rounded shell with bunny ears.", source)
                self.assertIn("Drawer storage for stationery.", source)
                self.assertNotIn("hidden joints", source)
            self.assertNotIn("Drawer storage", initial["detail_product_copy"])
            product.listing.bullet_points[0].value = "Later LLM rewrite"
            repeated = context_from_product(product, root)
            frozen = json.loads(repeated.product_facts_path.read_text(encoding="utf-8"))
            self.assertEqual(initial["detail_facts"], frozen["detail_facts"])
            self.assertEqual(initial["generation_product_copy"], frozen["generation_product_copy"])
            product.version += 1
            for bullet in product.listing.bullet_points:
                bullet.value = ""
            product.listing.description.value = ""
            cleared = context_from_product(product, root)
            self.assertFalse(any(json.loads(cleared.product_facts_path.read_text(encoding="utf-8"))["detail_facts"].values()))

    def test_amazon_ignores_obsolete_attributes_and_always_uses_current_listing(self):
        from app.domain.contracts import ProductDraft
        from app.pipeline.context import context_from_product

        for fields in ({"attributes": ""}, {"design_inspiration": "Hidden old shell", "function": "Hidden old use"}):
            with self.subTest(fields=fields), tempfile.TemporaryDirectory() as temporary:
                product = ProductDraft(form_data=fields)
                product.listing.description.value = "Current listing storage function"
                product.form_data["description_zh"] = "旧的中文商品描述"
                context = context_from_product(product, Path(temporary))
                facts = json.loads(context.product_facts_path.read_text(encoding="utf-8"))
                self.assertEqual(set(facts["detail_facts"].values()), {"Current listing storage function"})
                product.version += 1
                product.listing.description.value = ""
                context = context_from_product(product, Path(temporary))
                facts = json.loads(context.product_facts_path.read_text(encoding="utf-8"))
                self.assertFalse(any(facts["detail_facts"].values()))

    def test_verified_plan_does_not_send_unselected_listing_facts_to_generator(self):
        plan = {"mode": "verified_source_excerpts", "slots": {
            DETAIL_SLOTS[0]: [{"label": "Rounded shell", "source_quote": "Rounded shell"}],
        }}
        prompt = image_prompt(
            load_image_modules(IMAGE_MODULES_CONFIG)[1], "Organizer", "{{product_copy}}", "en",
            detail_fact_copy="Rounded shell. Pull out the drawer and fill it.", detail_content_plan=plan,
        )
        self.assertIn("Rounded shell", prompt)
        self.assertNotIn("Pull out the drawer and fill it", prompt)
        self.assertIn("原图关闭的抽屉", prompt)

    def setUp(self):
        self.sources = {
            DETAIL_SLOTS[0]: "采用星尘旋涡浮雕与分区纹理握柄。",
            DETAIL_SLOTS[1]: "适用于角色扮演、派对道具。",
        }
        self.payload = {"slots": {
            DETAIL_SLOTS[0]: [{
                "label": "星尘旋涡浮雕", "source_quote": "采用星尘旋涡浮雕与分区纹理握柄。",
                "kind": "visible_detail", "visible_in_input": True,
            }],
            DETAIL_SLOTS[1]: [{
                "label": "角色扮演", "source_quote": "适用于角色扮演、派对道具。",
                "kind": "usage",
            }],
        }}

    def test_separate_evidence_and_prompts(self):
        slots, rejected = normalize_content_plan(self.payload, self.sources, "zh-CN")
        self.assertFalse(rejected)
        plan = {"mode": "verified_source_excerpts", "slots": slots}
        for module in load_image_modules(IMAGE_MODULES_CONFIG)[1:3]:
            slot = module["slot"]
            other = DETAIL_SLOTS[1] if slot == DETAIL_SLOTS[0] else DETAIL_SLOTS[0]
            prompt = image_prompt(
                module, "商品", "{{product_copy}}", "zh-CN",
                detail_fact_copy=self.sources[slot], detail_content_plan=plan,
            )
            self.assertIn(slots[slot][0]["label"], prompt)
            self.assertNotIn(slots[other][0]["label"], prompt)
            record = slots[slot][0]
            self.assertEqual(
                self.sources[slot][record["source_start"]:record["source_end"]],
                record["source_quote"],
            )

    def test_rejects_cross_slot_invention_invisible_and_appearance_as_function(self):
        cases = [
            (DETAIL_SLOTS[0], {"label": "角色扮演", "source_quote": self.sources[DETAIL_SLOTS[1]]}),
            (DETAIL_SLOTS[1], {"label": "舒适耐用"}),
            (DETAIL_SLOTS[0], {"visible_in_input": False}),
            (DETAIL_SLOTS[1], {"kind": "visible_detail"}),
        ]
        for slot, changes in cases:
            with self.subTest(changes=changes):
                payload = json.loads(json.dumps(self.payload))
                payload["slots"][slot][0].update(changes)
                slots, rejected = normalize_content_plan(payload, self.sources, "zh-CN")
                self.assertTrue(rejected)
                self.assertFalse(slots[slot])

    def test_rejects_positive_excerpt_of_restricted_source_even_when_quote_omits_restriction(self):
        for source, label in (("不能水洗。", "水洗"), ("仅限室内使用。", "室内使用"), ("Do not wash.", "wash")):
            with self.subTest(source=source):
                sources = {DETAIL_SLOTS[0]: "", DETAIL_SLOTS[1]: source}
                payload = {"slots": {DETAIL_SLOTS[0]: [], DETAIL_SLOTS[1]: [{
                    "label": label, "source_quote": label, "kind": "operation",
                }]}}
                _, rejected = normalize_content_plan(payload, sources, "zh-CN" if "。" in source else "en")
                self.assertTrue(rejected)

    def test_english_translation_keeps_original_evidence(self):
        self.payload["slots"][DETAIL_SLOTS[0]][0].update(
            label="Stardust swirl relief", source_label="星尘旋涡浮雕",
        )
        self.payload["slots"][DETAIL_SLOTS[1]][0].update(label="Role play", source_label="角色扮演")
        slots, rejected = normalize_content_plan(self.payload, self.sources, "en")
        self.assertFalse(rejected)
        self.assertEqual(slots[DETAIL_SLOTS[1]][0]["source_label"], "角色扮演")

    def test_cleared_attributes_do_not_restore_hidden_fields(self):
        self.assertEqual(
            detail_sources_from_fields({"attributes": [], "function": "旧字段"}),
            dict.fromkeys(DETAIL_SLOTS, ""),
        )

    def test_detail_sections_are_order_independent_and_never_become_functions(self):
        sections = [
            "设计灵感：服务员端餐盘造型。",
            "特点细节：柜台前板有竖向凹槽；导轨隐藏于柜台内。",
            "功能：按铃后餐盘前探；松手收回。",
        ]
        expected = {
            DETAIL_SLOTS[0]: "服务员端餐盘造型。\n柜台前板有竖向凹槽；导轨隐藏于柜台内。",
            DETAIL_SLOTS[1]: "按铃后餐盘前探；松手收回。",
        }
        for order in itertools.permutations(sections):
            with self.subTest(order=order):
                self.assertEqual(detail_sources_from_fields({"attributes": "\n".join(order)}), expected)
                self.assertEqual(detail_sources_from_fields({"attributes": list(order)}), expected)

    def test_details_without_inspiration_and_cleared_details(self):
        self.assertEqual(detail_sources_from_fields({
            "attributes": "功能：按铃后餐盘前探。\n特点细节：柜台前板有竖向凹槽。",
        }), {
            DETAIL_SLOTS[0]: "柜台前板有竖向凹槽。",
            DETAIL_SLOTS[1]: "按铃后餐盘前探。",
        })
        self.assertEqual(detail_sources_from_fields({
            "attributes": "设计灵感：\n特点细节：\n功能：按铃后餐盘前探。",
            "feature_details": "已删除的旧细节",
        }), {
            DETAIL_SLOTS[0]: "", DETAIL_SLOTS[1]: "按铃后餐盘前探。",
        })
        self.assertEqual(detail_sources_from_fields({
            "design_inspiration": "角色造型", "feature_details": "竖向凹槽", "function": "按压",
        }), {DETAIL_SLOTS[0]: "角色造型\n竖向凹槽", DETAIL_SLOTS[1]: "按压"})
        self.assertEqual(
            detail_sources_from_fields({"attributes": "无分区的手工描述"}),
            dict.fromkeys(DETAIL_SLOTS, "无分区的手工描述"),
        )

    def test_atomic_cache_reused_across_slots_and_concurrent_calls_and_invalidated_by_source(self):
        gate = threading.Lock()

        @contextmanager
        def lock(*args, **kwargs):
            with gate:
                yield

        with tempfile.TemporaryDirectory() as temporary:
            destination = Path(temporary)
            image = destination / "original.jpg"
            image.write_bytes(b"test-original")
            options = dict(
                sources=self.sources, input_images=[image], language="zh-CN",
                config={"AIHUB_BASE_URL": "https://example.invalid", "AIHUB_API_KEY": "test"},
                destination=destination,
            )
            response = {"output_text": json.dumps(self.payload, ensure_ascii=False)}
            with (
                patch("app.generation.detail_content.product_image_generation_lock", lock),
                patch("app.generation.detail_content.vision_request_slot", return_value=nullcontext()),
                patch("app.generation.detail_content._response_text", return_value=response["output_text"]),
                patch("app.generation.detail_content.http_json", return_value={}) as request,
            ):
                with ThreadPoolExecutor(max_workers=3) as pool:
                    plans = list(pool.map(lambda _: prepare_detail_content_plan(**options), range(3)))
                self.assertEqual(request.call_count, 1)
                self.assertTrue(all(plan["mode"] == "verified_source_excerpts" for plan in plans))
                options["sources"] = {**self.sources, DETAIL_SLOTS[1]: self.sources[DETAIL_SLOTS[1]] + "适用聚会。"}
                prepare_detail_content_plan(**options)
                self.assertEqual(request.call_count, 2)
                # A malformed old cache must not crash subsequent planning.
                (destination / "detail_content_plan.json").write_text("[]", encoding="utf-8")
                prepare_detail_content_plan(**options)
                self.assertEqual(request.call_count, 3)

    def test_failure_cached_without_repeated_network_requests_and_cancel_not_swallowed(self):
        with tempfile.TemporaryDirectory() as temporary:
            destination = Path(temporary)
            image = destination / "original.jpg"
            image.write_bytes(b"original")
            options = dict(
                sources=self.sources, input_images=[image], language="zh-CN",
                config={"AIHUB_BASE_URL": "https://example.invalid", "AIHUB_API_KEY": "test"},
                destination=destination,
            )
            with (
                patch("app.generation.detail_content.product_image_generation_lock", return_value=nullcontext()),
                patch("app.generation.detail_content.vision_request_slot", return_value=nullcontext()),
                patch("app.generation.detail_content.http_json", side_effect=TimeoutError("timeout")) as request,
            ):
                plan = prepare_detail_content_plan(**options)
                self.assertEqual(plan["mode"], "inline_source_bound")
                self.assertEqual(request.call_count, 2)
                prepare_detail_content_plan(**options)
                self.assertEqual(request.call_count, 2)
                with self.assertRaises(ImageGenerationCancelled):
                    prepare_detail_content_plan(**options, cancel_check=lambda: True)


if __name__ == "__main__":
    unittest.main()
