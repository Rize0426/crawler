"""Text workflows can use the product-processing gateway and credentials."""

import json
from unittest import TestCase
from unittest.mock import patch

from app.config import text_api_endpoint
from app.domain.contracts import ProductDraft
from app.generation.text import optimize_listing
from app.importers.service import complete_missing_fields
from app.importers.translation import translate_missing_listing_fields
from app.pipeline.retrieval_seed import _translate_english_retrieval


def configuration(base_url):
    return {
        "AIHUB_BASE_URL": base_url,
        "AIHUB_API_KEY": "product-processing-key",
        "AIHUB_TEXT_MODEL": "gpt-5.6-terra",
        "AIHUB_LIGHT_TEXT_MODEL": "",
        "AIHUB_IMAGE_BASE_URL": "https://image.example/v1",
        "AIHUB_IMAGE_API_KEY": "image-key",
        "AIHUB_PRODUCT_PROCESSING_BASE_URL": "https://api.trizhi.com/v1/chat/completions",
        "AIHUB_PRODUCT_PROCESSING_API_KEY": "product-processing-key",
        "AIHUB_PRODUCT_PROCESSING_MODEL": "gpt-5.6-terra",
    }


def chat_response(**fields):
    return {
        "id": "text-result",
        "choices": [{"message": {"content": json.dumps(fields)}}],
    }


class TextGatewayTests(TestCase):
    def assert_product_gateway(self, request):
        request.assert_called_once()
        self.assertEqual(request.call_args.args[0], "https://api.trizhi.com/v1/chat/completions")
        self.assertEqual(request.call_args.kwargs["api_key"], "product-processing-key")
        payload = request.call_args.kwargs["payload"]
        self.assertEqual(payload["model"], "gpt-5.6-terra")
        self.assertIn("messages", payload)
        self.assertNotIn("input", payload)

    def test_root_and_full_endpoint_for_each_protocol(self):
        for style, suffix in (
            ("chat_completions", "/chat/completions"),
            ("responses", "/responses"),
        ):
            for address in (
                "https://gateway.example/v1",
                "https://gateway.example/v1/",
                "https://gateway.example/v1" + suffix,
                " https://gateway.example/v1" + suffix + "/ ",
            ):
                with self.subTest(style=style, address=address):
                    self.assertEqual(
                        text_api_endpoint(address, style), "https://gateway.example/v1" + suffix,
                    )

    def test_wrong_protocol_is_rejected(self):
        for address, style in (
            ("https://gateway.example/v1/responses", "chat_completions"),
            ("https://gateway.example/v1/chat/completions", "responses"),
            ("https://gateway.example/v1", "invalid"),
            ("", "chat_completions"),
        ):
            with self.subTest(address=address, style=style), self.assertRaises(ValueError):
                text_api_endpoint(address, style)

    def test_text_workflows_use_configured_product_gateway(self):
        for base_url in (
            "https://api.trizhi.com/v1",
            "https://api.trizhi.com/v1/chat/completions/",
        ):
            settings = configuration(base_url)
            with self.subTest(base_url=base_url, workflow="listing_translation"):
                draft = ProductDraft(form_data={"title_zh": "\u684c\u9762\u6536\u7eb3\u76d2"})
                with patch("app.importers.translation.http_json", return_value=chat_response(
                    title="Desktop Storage Organizer",
                )) as request:
                    translated, audit = translate_missing_listing_fields(draft, settings)
                self.assert_product_gateway(request)
                self.assertTrue(audit["ok"])
                self.assertEqual(audit["endpoint"], "/v1/chat/completions")
                self.assertEqual(translated.listing.english_title.value, "Desktop Storage Organizer")

            with self.subTest(base_url=base_url, workflow="retrieval_translation"):
                with patch("app.pipeline.retrieval_seed.http_json", return_value=chat_response(
                    title="Desktop Storage Organizer",
                    core_phrase="desktop organizer", search_terms="desktop storage organizer",
                )) as request:
                    result, audit = _translate_english_retrieval(
                        {"title": "\u684c\u9762\u6536\u7eb3\u76d2"}, settings,
                    )
                self.assert_product_gateway(request)
                self.assertTrue(audit["ok"])
                self.assertEqual(audit["endpoint"], "/v1/chat/completions")
                self.assertEqual(result["core_phrase"], "desktop organizer")

            with self.subTest(base_url=base_url, workflow="listing_optimization"):
                with patch("app.generation.text.http_json", return_value=chat_response(
                    title="Desktop Storage Organizer", bullet_points=["1", "2", "3", "4", "5"],
                    description="Desktop storage.", search_terms="desktop organizer",
                )) as request:
                    listing, audit = optimize_listing(
                        settings,
                        {"title": "Organizer", "bullets": "", "description": "", "search_terms": ""},
                        "", [],
                    )
                self.assert_product_gateway(request)
                self.assertTrue(audit["ok"])
                self.assertEqual(audit["request_path"], "/v1/chat/completions")
                self.assertEqual(listing["title"], "Desktop Storage Organizer")

            with self.subTest(base_url=base_url, workflow="missing_facts"):
                with patch("app.importers.service.http_json", return_value=chat_response(
                    weight=0.25,
                )) as request:
                    draft, audit = complete_missing_fields(
                        ProductDraft(), "The item weighs about 250 grams.", settings,
                    )
                self.assert_product_gateway(request)
                self.assertTrue(audit["called"])
                self.assertEqual(draft.weight.value, 0.25)
                self.assertIsNone(draft.spu.value)

    def test_mismatched_primary_endpoint_still_allows_independent_fallback(self):
        settings = configuration("https://api.trizhi.com/v1/responses")
        settings.update({
            "AIHUB_TEXT_FALLBACK_BASE_URL": "https://backup.example/v1/responses",
            "AIHUB_TEXT_FALLBACK_API_KEY": "backup-key",
            "AIHUB_TEXT_FALLBACK_MODEL": "backup-model",
            "AIHUB_TEXT_FALLBACK_API_STYLE": "responses",
        })
        draft = ProductDraft(form_data={"title_zh": "\u684c\u9762\u6536\u7eb3\u76d2"})
        with patch("app.importers.translation.http_json", return_value={
            "output_text": json.dumps({"title": "Desktop Storage Organizer"}),
        }) as request:
            _, audit = translate_missing_listing_fields(draft, settings)
        request.assert_called_once()
        self.assertEqual(request.call_args.args[0], "https://backup.example/v1/responses")
        self.assertEqual(request.call_args.kwargs["api_key"], "backup-key")
        self.assertTrue(audit["ok"])
        self.assertEqual([attempt["ok"] for attempt in audit["attempts"]], [False, True])
