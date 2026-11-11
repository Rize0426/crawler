from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from app.domain.contracts import ImageTextLanguage, ProductDraft, ProductStatus
from app.pipeline import stages as pipeline_stages
from app.pipeline.retrieval_seed import (
    RETRIEVAL_SEED_VERSION,
    RetrievalSeedError,
    resolve_retrieval_seed,
)
from app.product_sources import ProductSourceKind, source_route_for_source


class RetrievalSeedTests(unittest.TestCase):
    def test_short_core_and_subject_synonym_are_searched_before_long_copy(self) -> None:
        response = {"choices": [{"message": {"content": json.dumps({
            "title": "3D Printed Courier Signing Figure with Pressable Package",
            "core_phrase": "courier figurine",
            "search_terms": "courier figurine retractable pen",
            "alternate_queries": ["delivery man figurine", "mailman figurine"],
        })}}]}
        with tempfile.TemporaryDirectory() as directory:
            context = self._context(Path(directory), title="快递员签收笔退休")
            events = []
            context.progress_callback = events.append
            with patch.object(
                pipeline_stages, "_run_stage",
                side_effect=lambda current, _step, handler: handler(current)[0],
            ), patch("app.config.load_dotenv", return_value={
                "AIHUB_BASE_URL": "https://text.example/v1",
                "AIHUB_API_KEY": "secret", "AIHUB_TEXT_MODEL": "text-model",
            }), patch(
                "app.pipeline.retrieval_seed.http_json", return_value=response,
            ), patch(
                "app.pipeline.search.fetch_es_candidates", return_value=[],
            ) as indexed, patch(
                "app.product_sources.amazon.cli.run_browser_collection",
                return_value=([
                    {"id": "MATCH", "title": "Delivery Man Figurine Desk Ornament"},
                    {"id": "WRONG", "title": "Spiral Fidget Toy Desk Ornament"},
                ], {"returncode": 0}),
            ) as browser:
                result = pipeline_stages.collect_candidates(context)
            self.assertEqual(indexed.call_args_list[0].args[1], "courier figurine")
            self.assertEqual(browser.call_args.args[1], ["courier figurine", "delivery man figurine"])
            self.assertEqual(result["combined_count"], 1)
            self.assertIn("searching_amazon", [event["state"] for event in events])
            self.assertEqual(events[-1]["candidate_count"], 1)
            saved = json.loads((Path(directory) / "relevant_candidates.json").read_text())
            self.assertEqual([item["id"] for item in saved], ["MATCH"])

    def test_custom_subtitle_has_its_own_query_and_invalidates_cache(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            context = self._context(Path(directory))
            draft = ProductDraft.model_validate_json(context.product_draft_path.read_text(encoding="utf-8"))
            draft.form_data.update(title_en="Windmill House Model", search_keyword_en="windmill house model")
            draft.main_image_subtitle.value = "hand crank windmill desk ornament"
            context.product_draft_path.write_text(draft.model_dump_json(), encoding="utf-8")
            route = source_route_for_source(ProductSourceKind.AMAZON)
            first = resolve_retrieval_seed(context, route, {})
            self.assertEqual(first["search_terms"], "windmill house model")
            self.assertEqual(first["subtitle_query"], "hand crank windmill desk ornament")
            draft.main_image_subtitle.value = "rotating windmill house ornament"
            context.product_draft_path.write_text(draft.model_dump_json(), encoding="utf-8")
            second = resolve_retrieval_seed(context, route, {})
            self.assertNotEqual(first["input_fingerprint"], second["input_fingerprint"])
            self.assertEqual(second["subtitle_query"], draft.main_image_subtitle.value)

    def test_chinese_subtitle_is_translated_and_default_is_not_searched(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            context = self._context(Path(directory))
            draft = ProductDraft.model_validate_json(context.product_draft_path.read_text(encoding="utf-8"))
            draft.form_data.update(title_en="Windmill House Model", search_keyword_en="windmill house model")
            context.product_draft_path.write_text(draft.model_dump_json(), encoding="utf-8")
            route = source_route_for_source(ProductSourceKind.AMAZON)
            with patch("app.pipeline.retrieval_seed._translate_english_retrieval") as translate:
                first = resolve_retrieval_seed(context, route, {})
                self.assertEqual(first["subtitle_query"], "")
                translate.assert_not_called()
            draft.main_image_subtitle.value = "手摇风车小屋摆件"
            context.product_draft_path.write_text(draft.model_dump_json(), encoding="utf-8")
            with patch(
                "app.pipeline.retrieval_seed._translate_english_retrieval",
                return_value=({"search_terms": "hand crank windmill house ornament"}, {"ok": True}),
            ) as translate:
                second = resolve_retrieval_seed(context, route, {})
            self.assertEqual(second["subtitle_query"], "hand crank windmill house ornament")
            self.assertEqual(translate.call_args.args[0]["title"], "手摇风车小屋摆件")

    def test_subtitle_search_is_bounded_and_keeps_original_identity_filter(self) -> None:
        from app.vision.candidate_retrieval import RetrievalIntent, candidate_is_eligible, reference_search_queries

        queries = reference_search_queries(["windmill house model", "windmill assembly"], "desk ornament")
        self.assertEqual(queries, ["windmill house model", "desk ornament"])
        intent = RetrievalIntent.from_listing("windmill house model", "Windmill House Model")
        self.assertFalse(candidate_is_eligible({"title": "Desk ornament serving tray"}, intent))
        self.assertEqual(
            reference_search_queries(["windmill house model", "windmill assembly"], "Windmill House Model"),
            ["windmill house model", "windmill assembly"],
        )

    def test_main_and_chinese_subtitle_share_one_translation_request(self) -> None:
        config = {
            "AIHUB_BASE_URL": "https://text.example/v1",
            "AIHUB_API_KEY": "test-key", "AIHUB_TEXT_MODEL": "text-model",
        }
        with tempfile.TemporaryDirectory() as directory:
            context = self._context(Path(directory))
            draft = ProductDraft.model_validate_json(context.product_draft_path.read_text(encoding="utf-8"))
            draft.main_image_subtitle.value = "手摇风车小屋摆件"
            context.product_draft_path.write_text(draft.model_dump_json(), encoding="utf-8")
            response = self._translation_response()
            parsed = json.loads(response["choices"][0]["message"]["content"])
            parsed["subtitle_query"] = "hand crank windmill house ornament"
            response["choices"][0]["message"]["content"] = json.dumps(parsed)
            with patch("app.pipeline.retrieval_seed.http_json", return_value=response) as request:
                result = resolve_retrieval_seed(context, source_route_for_source(ProductSourceKind.AMAZON), config)
                resolve_retrieval_seed(context, source_route_for_source(ProductSourceKind.AMAZON), config)
            request.assert_called_once()
            prompt = request.call_args.kwargs["payload"]["messages"][1]["content"]
            self.assertIn("手摇风车小屋摆件", prompt)
            self.assertEqual(result["subtitle_query"], parsed["subtitle_query"])
            self.assertTrue(result["translation"]["subtitle"]["shared_with_main"])

    def test_bad_optional_subtitle_never_blocks_or_repeats_main_request(self) -> None:
        for subtitle in (None, [], "未翻译", "one two three four five six seven"):
            with self.subTest(subtitle=subtitle), tempfile.TemporaryDirectory() as directory:
                context = self._context(Path(directory))
                draft = ProductDraft.model_validate_json(context.product_draft_path.read_text(encoding="utf-8"))
                draft.main_image_subtitle.value = "手摇风车小屋摆件"
                context.product_draft_path.write_text(draft.model_dump_json(), encoding="utf-8")
                response = self._translation_response()
                parsed = json.loads(response["choices"][0]["message"]["content"])
                parsed["subtitle_query"] = subtitle
                response["choices"][0]["message"]["content"] = json.dumps(parsed)
                with patch("app.pipeline.retrieval_seed.http_json", return_value=response) as request:
                    result = resolve_retrieval_seed(context, source_route_for_source(ProductSourceKind.AMAZON), {
                        "AIHUB_BASE_URL": "https://text.example/v1", "AIHUB_API_KEY": "test-key",
                        "AIHUB_TEXT_MODEL": "text-model",
                    })
                request.assert_called_once()
                self.assertEqual(result["status"], "resolved")
                self.assertEqual(result["subtitle_query"], "")
                self.assertFalse(result["translation"]["subtitle"]["ok"])

    def test_subtitle_only_success_cache_survives_other_source_changes(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            context = self._context(Path(directory))
            draft = ProductDraft.model_validate_json(context.product_draft_path.read_text(encoding="utf-8"))
            draft.form_data.update(title_en="Windmill House", search_keyword_en="windmill house model")
            draft.main_image_subtitle.value = "手摇风车小屋摆件"
            context.product_draft_path.write_text(draft.model_dump_json(), encoding="utf-8")
            route = source_route_for_source(ProductSourceKind.AMAZON)
            with patch(
                "app.pipeline.retrieval_seed._translate_english_retrieval",
                return_value=({"search_terms": "hand crank windmill house ornament"}, {"ok": True}),
            ) as translate:
                resolve_retrieval_seed(context, route, {})
                draft.form_data["attributes"] = "Edited construction notes"
                context.product_draft_path.write_text(draft.model_dump_json(), encoding="utf-8")
                second = resolve_retrieval_seed(context, route, {})
                translate.assert_called_once()
                self.assertTrue(second["translation"]["subtitle"]["cached"])
                draft.main_image_subtitle.value = "旋转风车摆件"
                context.product_draft_path.write_text(draft.model_dump_json(), encoding="utf-8")
                resolve_retrieval_seed(context, route, {})
                self.assertEqual(translate.call_count, 2)

    def test_failed_subtitle_only_translation_does_not_block_main_query(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            context = self._context(Path(directory))
            draft = ProductDraft.model_validate_json(context.product_draft_path.read_text(encoding="utf-8"))
            draft.form_data.update(title_en="Windmill House", search_keyword_en="windmill house model")
            draft.main_image_subtitle.value = "手摇风车小屋摆件"
            context.product_draft_path.write_text(draft.model_dump_json(), encoding="utf-8")
            with patch(
                "app.pipeline.retrieval_seed._translate_english_retrieval",
                return_value=({}, {"called": True, "ok": False, "error": "timeout"}),
            ):
                result = resolve_retrieval_seed(context, source_route_for_source(ProductSourceKind.AMAZON), {})
            self.assertEqual(result["status"], "resolved")
            self.assertEqual(result["core_phrase"], "windmill house model")
            self.assertEqual(result["subtitle_query"], "")

    def test_stage_transitions_reuse_translation_but_changed_facts_invalidate_it(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            context = self._context(Path(directory))
            route = source_route_for_source(ProductSourceKind.AMAZON)
            config = {
                "AIHUB_BASE_URL": "https://text.example/v1",
                "AIHUB_API_KEY": "secret", "AIHUB_TEXT_MODEL": "text-model",
            }
            with patch(
                "app.pipeline.retrieval_seed.http_json", return_value=self._translation_response(),
            ) as request:
                first = resolve_retrieval_seed(context, route, config)
                draft = ProductDraft.model_validate_json(context.product_draft_path.read_text(encoding="utf-8"))
                draft.status = ProductStatus.RANKING
                draft.last_error = None
                context.product_draft_path.write_text(draft.model_dump_json(indent=2), encoding="utf-8")
                second = resolve_retrieval_seed(context, route, config)
                self.assertEqual(first["input_fingerprint"], second["input_fingerprint"])
                request.assert_called_once()
                draft.form_data["attributes"] = "Changed physical construction"
                context.product_draft_path.write_text(draft.model_dump_json(indent=2), encoding="utf-8")
                third = resolve_retrieval_seed(context, route, config)
                self.assertNotEqual(first["input_fingerprint"], third["input_fingerprint"])
                self.assertEqual(request.call_count, 2)

    def _context(
        self, root: Path,
        title: str = "3D打印风车小屋拼装模型 / 创意桌面建筑摆件",
        attributes: str = "四瓣风车造型，侧边手摇手柄，可联动风叶旋转",
    ) -> SimpleNamespace:
        seed_path = root / "seed_listing.txt"
        seed_path.write_text(
            "\n".join((
                "【建议标题｜中文】",
                title,
                "【Suggested Title | English】",
                "",
                "【搜索词建议｜中文】",
                "风车小屋 拼装模型 桌面摆件",
                "【Search Terms | English】",
                "",
            )),
            encoding="utf-8",
        )
        draft = ProductDraft()
        draft.title.value = title
        draft.listing.english_title.value = draft.title.value
        draft.form_data = {
            "title_zh": draft.title.value,
            "attributes": attributes,
        }
        draft_path = root / "product_draft.json"
        draft_path.write_text(draft.model_dump_json(indent=2), encoding="utf-8")
        return SimpleNamespace(
            output_dir=root,
            seed_listing_path=seed_path,
            product_draft_path=draft_path,
            product_id=draft.id,
            product_source=ProductSourceKind.AMAZON,
            image_text_language=ImageTextLanguage.ZH_CN,
            seed_images=[],
            service_options=SimpleNamespace(offline=False, skip_visuals=True),
        )

    @staticmethod
    def _translation_response() -> dict:
        return {
            "id": "retrieval-translation-1",
            "choices": [{"message": {"content": json.dumps({
                "title": "3D Printed Windmill House Assembly Model Desk Decor",
                "core_phrase": "windmill house model",
                "search_terms": "3D printed windmill house model",
            })}}],
        }

    @staticmethod
    def _responses_translation_response() -> dict:
        return {
            "id": "resp-fallback",
            "output": [{
                "type": "message",
                "content": [{
                    "type": "output_text",
                    "text": json.dumps({
                        "title": "Star Wish Stardust Magic Wand",
                        "core_phrase": "stardust magic wand",
                        "search_terms": "star wish stardust magic wand",
                    }),
                }],
            }],
        }

    def test_amazon_route_translates_chinese_category_and_caches_it(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            context = self._context(Path(directory))
            route = source_route_for_source(ProductSourceKind.AMAZON)
            config = {
                "AIHUB_BASE_URL": "https://text.example/v1",
                "AIHUB_API_KEY": "secret",
                "AIHUB_TEXT_MODEL": "text-model",
            }
            with patch(
                "app.pipeline.retrieval_seed.http_json", return_value=self._translation_response(),
            ) as request:
                first = resolve_retrieval_seed(context, route, config)
                second = resolve_retrieval_seed(context, route, {})

        self.assertEqual(first["source"], "amazon")
        self.assertEqual(first["language"], "en")
        self.assertEqual(first["core_phrase"], "windmill house model")
        self.assertEqual(first["resolution_source"], "translated_chinese_facts")
        self.assertEqual(first["resolver_version"], RETRIEVAL_SEED_VERSION)
        self.assertTrue(first["translation"]["called"])
        self.assertTrue(first["translation"]["ok"])
        self.assertEqual(second["core_phrase"], first["core_phrase"])
        request.assert_called_once()

    def test_candidate_collection_keeps_amazon_route_for_chinese_miaoshou_title(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            context = self._context(Path(directory))
            candidates = [
                {
                    "id": f"ASIN-{index}", "title": f"Windmill House Model Desk Decor {index}",
                    "image_urls": [f"https://example.test/{index}.jpg"],
                }
                for index in range(10)
            ]
            config = {
                "AIHUB_BASE_URL": "https://text.example/v1",
                "AIHUB_API_KEY": "secret",
                "AIHUB_TEXT_MODEL": "text-model",
            }
            with patch.object(
                pipeline_stages, "_run_stage",
                side_effect=lambda current, _step, handler: handler(current)[0],
            ), patch("app.config.load_dotenv", return_value=config), patch(
                "app.pipeline.retrieval_seed.http_json", return_value=self._translation_response(),
            ) as translation, patch(
                "app.pipeline.search.fetch_es_candidates", return_value=candidates,
            ), patch(
                "app.product_sources.amazon.cli.run_browser_collection",
            ) as browser:
                result = pipeline_stages.collect_candidates(context)

            saved = json.loads((Path(directory) / "relevant_candidates.json").read_text(encoding="utf-8"))

        self.assertEqual(result["source"], "amazon")
        self.assertEqual(result["core_phrase"], "windmill house model")
        self.assertEqual(result["combined_count"], 10)
        self.assertEqual(len(saved), 10)
        translation.assert_called_once()
        browser.assert_not_called()

    def test_translation_uses_independent_fallback_channel_after_primary_network_failure(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            context = self._context(
                Path(directory), title="创意星愿配件", attributes="星形顶部，手持长杆造型",
            )
            route = source_route_for_source(ProductSourceKind.AMAZON)
            config = {
                "AIHUB_BASE_URL": "https://primary.example/v1",
                "AIHUB_API_KEY": "primary-key",
                "AIHUB_TEXT_MODEL": "primary-model",
                "AIHUB_IMAGE_BASE_URL": "https://fallback.example/v1",
                "AIHUB_IMAGE_API_KEY": "fallback-key",
                "AIHUB_TEXT_FALLBACK_MODEL": "gpt-5.6-luna",
            }
            with patch(
                "app.pipeline.retrieval_seed.http_json",
                side_effect=[OSError("Network is unreachable"), self._responses_translation_response()],
            ) as request:
                result = resolve_retrieval_seed(context, route, config)

        self.assertEqual(result["resolution_source"], "translated_chinese_facts")
        self.assertEqual(result["translation"]["channel"], "alternate_fallback")
        self.assertEqual(result["translation"]["model"], "gpt-5.6-luna")
        self.assertEqual(result["translation"]["api_host"], "fallback.example")
        self.assertEqual(result["translation"]["endpoint"], "/v1/responses")
        self.assertEqual(result["translation"]["attempts"][0]["api_host"], "primary.example")
        self.assertEqual(result["translation"]["attempts"][0]["endpoint"], "/v1/chat/completions")
        self.assertEqual([item["ok"] for item in result["translation"]["attempts"]], [False, True])
        self.assertEqual(request.call_args_list[0].args[0], "https://primary.example/v1/chat/completions")
        self.assertEqual(request.call_args_list[1].args[0], "https://fallback.example/v1/responses")
        self.assertEqual(request.call_args_list[1].kwargs["payload"]["model"], "gpt-5.6-luna")
        self.assertEqual(request.call_args_list[1].kwargs["retries"], 1)

    def test_translation_uses_sol_rescue_after_luna_failure(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            context = self._context(Path(directory), title="星愿星尘魔法棒")
            route = source_route_for_source(ProductSourceKind.AMAZON)
            config = {
                "AIHUB_BASE_URL": "https://primary.example/v1",
                "AIHUB_API_KEY": "primary-key",
                "AIHUB_TEXT_MODEL": "primary-model",
                "AIHUB_IMAGE_BASE_URL": "https://fallback.example/v1",
                "AIHUB_IMAGE_API_KEY": "fallback-key",
                "AIHUB_TEXT_FALLBACK_MODEL": "gpt-5.6-luna",
                "AIHUB_VISION_PRIMARY_MODEL": "gpt-5.6-sol",
                "AIHUB_VISION_FALLBACK_MODEL": "gpt-5.6-luna",
            }
            with patch(
                "app.pipeline.retrieval_seed.http_json",
                side_effect=[
                    OSError("Network is unreachable"),
                    RuntimeError("HTTP 502"),
                    self._responses_translation_response(),
                ],
            ) as request:
                result = resolve_retrieval_seed(context, route, config)

        self.assertEqual(result["translation"]["model"], "gpt-5.6-sol")
        self.assertEqual(
            [item["model"] for item in result["translation"]["attempts"]],
            ["primary-model", "gpt-5.6-luna", "gpt-5.6-sol"],
        )
        self.assertEqual(
            [call.kwargs["payload"]["model"] for call in request.call_args_list],
            ["primary-model", "gpt-5.6-luna", "gpt-5.6-sol"],
        )
        self.assertEqual(request.call_args_list[2].args[0], "https://fallback.example/v1/responses")

    def test_translation_rejects_malformed_or_generic_english_fields(self) -> None:
        invalid_results = (
            {
                "title": "Star Wish Magic Wand", "core_phrase": "magic wand",
                "search_terms": ["star wish magic wand"],
            },
            {
                "title": "星愿 Magic Wand", "core_phrase": "magic wand",
                "search_terms": "star wish magic wand",
            },
            {
                "title": "Star Wish Magic Wand", "core_phrase": "product",
                "search_terms": "star wish magic wand",
            },
        )
        config = {
            "AIHUB_BASE_URL": "https://primary.example/v1",
            "AIHUB_API_KEY": "primary-key",
            "AIHUB_TEXT_MODEL": "primary-model",
        }
        route = source_route_for_source(ProductSourceKind.AMAZON)
        for parsed in invalid_results:
            response = {
                "id": "invalid-response",
                "choices": [{"message": {"content": json.dumps(parsed)}}],
            }
            with self.subTest(parsed=parsed), tempfile.TemporaryDirectory() as directory, patch(
                "app.pipeline.retrieval_seed.http_json", return_value=response,
            ):
                context = self._context(Path(directory), title="星愿星尘魔法棒")
                with self.assertRaises(RetrievalSeedError):
                    resolve_retrieval_seed(context, route, config)
                failed = json.loads(
                    (Path(directory) / "retrieval_seed.json").read_text(encoding="utf-8")
                )
                self.assertFalse(failed["translation"]["ok"])
                self.assertFalse(failed["translation"]["attempts"][0]["ok"])

    def test_old_dictionary_cache_is_invalidated_by_resolver_version(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            context = self._context(root, title="星愿星尘魔法棒")
            route = source_route_for_source(ProductSourceKind.AMAZON)
            old_digest = hashlib.sha256()
            old_digest.update(route.source.value.encode("utf-8"))
            old_digest.update(route.language.value.encode("utf-8"))
            old_digest.update(context.seed_listing_path.read_bytes())
            old_digest.update(context.product_draft_path.read_bytes())
            (root / "retrieval_seed.json").write_text(json.dumps({
                "status": "resolved",
                "input_fingerprint": old_digest.hexdigest(),
                "source": "amazon",
                "language": "en",
                "title": "Generic Product",
                "search_terms": "generic product",
                "core_phrase": "product",
                "resolution_source": "local_chinese_glossary",
            }), encoding="utf-8")
            config = {
                "AIHUB_BASE_URL": "https://primary.example/v1",
                "AIHUB_API_KEY": "primary-key",
                "AIHUB_TEXT_MODEL": "primary-model",
            }
            with patch(
                "app.pipeline.retrieval_seed.http_json",
                return_value=self._responses_translation_response(),
            ) as request:
                result = resolve_retrieval_seed(context, route, config)

        request.assert_called_once()
        self.assertNotEqual(result["input_fingerprint"], old_digest.hexdigest())
        self.assertEqual(result["resolver_version"], RETRIEVAL_SEED_VERSION)
        self.assertEqual(result["core_phrase"], "stardust magic wand")

    def test_malformed_cache_is_rebuilt_instead_of_blocking_collection(self) -> None:
        for contents in ("{broken", "[]", "null"):
            with self.subTest(contents=contents), tempfile.TemporaryDirectory() as directory:
                context = self._context(Path(directory))
                (Path(directory) / "retrieval_seed.json").write_text(contents, encoding="utf-8")
                with patch(
                    "app.pipeline.retrieval_seed.http_json", return_value=self._translation_response(),
                ) as request:
                    result = resolve_retrieval_seed(
                        context, source_route_for_source(ProductSourceKind.AMAZON), {
                            "AIHUB_BASE_URL": "https://text.example/v1",
                            "AIHUB_API_KEY": "test-key", "AIHUB_TEXT_MODEL": "text-model",
                        },
                    )
                request.assert_called_once()
                self.assertEqual(result["status"], "resolved")

    def test_confirmed_english_fields_bypass_translation(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            context = self._context(root, title="星愿星尘魔法棒")
            draft = ProductDraft.model_validate_json(
                context.product_draft_path.read_text(encoding="utf-8")
            )
            draft.form_data.update({
                "product_title_en": "Star Wish Stardust Magic Wand",
                "search_keyword_en": "stardust magic wand",
            })
            context.product_draft_path.write_text(draft.model_dump_json(indent=2), encoding="utf-8")
            route = source_route_for_source(ProductSourceKind.AMAZON)
            with patch("app.pipeline.retrieval_seed.http_json") as request:
                result = resolve_retrieval_seed(context, route, {})

        request.assert_not_called()
        self.assertEqual(result["resolution_source"], "confirmed_source_fields")
        self.assertEqual(result["title"], "Star Wish Stardust Magic Wand")
        self.assertEqual(result["core_phrase"], "stardust magic wand")


if __name__ == "__main__":
    unittest.main()
