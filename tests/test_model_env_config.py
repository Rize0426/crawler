"""Role-based environment aliases, deduplication and deployment wiring."""

import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from app.config import (
    external_references_enabled, image_api_connection, load_dotenv, normalize_model_config,
    product_processing_connection, reference_review_connection, unified_preparation_enabled,
)
from scripts.normalize_model_env import normalize_lines


class ModelEnvConfigTests(TestCase):
    def test_role_based_names_route_every_consumer_without_duplicated_keys(self):
        values = {
            "PRODUCT_AI_BASE_URL": "https://product.invalid/v1/chat/completions",
            "PRODUCT_AI_API_KEY": "product-secret", "PRODUCT_AI_MODEL": "product-model",
            "PRODUCT_AI_API_STYLE": "chat_completions",
            "IMAGE_AI_BASE_URL": "https://image.invalid/v1", "IMAGE_AI_API_KEY": "image-secret",
            "IMAGE_AI_MODEL": "image-model", "PRODUCT_PREPARATION_ENABLED": "true",
            "SUBJECT_REVIEW_PROVIDER": "product_processing", "REFERENCE_REVIEW_PROVIDER": "product_processing",
            "EXTERNAL_REFERENCES_ENABLED": "false",
        }
        normalized = normalize_model_config(values)
        self.assertEqual(image_api_connection(values), ("https://image.invalid/v1", "image-secret"))
        self.assertEqual(product_processing_connection(values),
                         ("https://product.invalid/v1/chat/completions", "product-secret", "product-model", "chat_completions"))
        self.assertEqual(reference_review_connection(values)[2], ("product-model",))
        self.assertEqual(normalized["AIHUB_BASE_URL"], values["PRODUCT_AI_BASE_URL"])
        self.assertEqual(normalized["AIHUB_API_KEY"], "product-secret")
        self.assertEqual(normalized["AIHUB_TEXT_MODEL"], "product-model")
        self.assertEqual(normalized["AIHUB_IMAGE_MODEL"], "image-model")
        self.assertEqual(normalized["AIHUB_SUBJECT_REVIEW_PROVIDER"], "product_processing")
        self.assertTrue(unified_preparation_enabled(values))
        self.assertFalse(external_references_enabled(values))

    def test_new_names_win_but_explicit_independent_text_route_stays_independent(self):
        config = normalize_model_config({
            "PRODUCT_AI_MODEL": "new", "AIHUB_PRODUCT_PROCESSING_MODEL": "old",
            "PRODUCT_AI_API_KEY": "product", "AIHUB_API_KEY": "independent-text",
        })
        self.assertEqual(config["AIHUB_PRODUCT_PROCESSING_MODEL"], "new")
        self.assertEqual(config["AIHUB_API_KEY"], "independent-text")
        self.assertEqual(config["AIHUB_TEXT_MODEL"], "new")

    def test_file_reads_ignore_bare_oss_obj_and_environment_can_override(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / ".env"
            path.write_text("PRODUCT_AI_MODEL=file\nPRODUCT_AI_API_KEY=secret\nOSS_OBJ\n", encoding="utf-8")
            with patch.dict(os.environ, {"PRODUCT_AI_MODEL": "environment"}, clear=True):
                config = load_dotenv(path)
        self.assertNotIn("OSS_OBJ", config)
        self.assertEqual(config["AIHUB_PRODUCT_PROCESSING_MODEL"], "environment")
        self.assertEqual(config["AIHUB_API_KEY"], "secret")

    def test_normalization_preserves_credentials_deduplicates_and_is_idempotent(self):
        original = (
            "AIHUB_BASE_URL=https://product.invalid/v1\nAIHUB_API_KEY=secret\nAIHUB_TEXT_MODEL=terra\n"
            "AIHUB_PRODUCT_PROCESSING_BASE_URL=https://product.invalid/v1/chat/completions\n"
            "AIHUB_PRODUCT_PROCESSING_API_KEY=secret\nAIHUB_PRODUCT_PROCESSING_MODEL=terra\n"
            "AIHUB_IMAGE_API_KEY=image-secret\nAIHUB_IMAGE_MODEL=image\nAIHUB_UNIFIED_PREPARATION=true\n"
            "AIHUB_LIGHT_TEXT_MODEL=\nAIHUB_TEXT_FALLBACK_MODELS=\n"
            "AIHUB_VISION_PRIMARY_MODEL=sol\nAIHUB_VISION_FALLBACK_MODEL=luna\n"
            "OSS_ACCESS_KEY_SECRET=oss-secret\nOSS_OBJ\nAMAZON_ES_URL=http://search.invalid\n# My existing note\n"
        )
        result = normalize_lines(original)
        self.assertEqual(normalize_lines(result), result)
        self.assertIn("PRODUCT_AI_API_KEY=secret\n", result)
        self.assertIn("IMAGE_AI_API_KEY=image-secret\n", result)
        self.assertIn("OSS_ACCESS_KEY_SECRET=oss-secret\n", result)
        self.assertIn("# My existing note", result)
        for old in ("AIHUB_BASE_URL=", "AIHUB_API_KEY=", "AIHUB_TEXT_MODEL=", "OSS_OBJ\n",
                    "AIHUB_VISION_", "AIHUB_LIGHT_TEXT_MODEL="):
            self.assertNotIn(old, result)

    def test_normalization_rejects_conflicts_and_keeps_distinct_legacy_route(self):
        for text in ("PRODUCT_AI_MODEL=new\nAIHUB_PRODUCT_PROCESSING_MODEL=old\n",
                     "PRODUCT_AI_MODEL=a\nPRODUCT_AI_MODEL=b\n", "BROKEN_LINE\n"):
            with self.subTest(text=text), self.assertRaises(ValueError):
                normalize_lines(text)
        result = normalize_lines("AIHUB_BASE_URL=https://different.invalid/v1\nPRODUCT_AI_BASE_URL=https://product.invalid/v1\n")
        self.assertIn("AIHUB_BASE_URL=https://different.invalid/v1", result)

    def test_legacy_text_consumer_can_use_deduplicated_responses_connection(self):
        from app.importers.translation import _translation_routes
        from app.vision.generated_subject import _subject_review_connection

        config = {"PRODUCT_AI_BASE_URL": "https://product.invalid/v1/responses",
                  "PRODUCT_AI_API_KEY": "secret", "PRODUCT_AI_MODEL": "terra",
                  "PRODUCT_AI_API_STYLE": "responses", "SUBJECT_REVIEW_PROVIDER": "product_processing"}
        self.assertEqual(_translation_routes(config)[0]["api_style"], "responses")
        self.assertEqual(_subject_review_connection(config),
                         ("https://product.invalid/v1/responses", "secret", ("terra",), "responses"))
