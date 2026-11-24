"""Bounded provider compatibility without accepting guessed extraction facts."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from PIL import Image

from app.http_client import HttpRequestError
from app.product_processing import extract_product, extraction_response_schema
from tests.test_product_processing import semantic_extraction


CONFIG = {"PRODUCT_AI_BASE_URL": "https://product.invalid/v1/chat/completions",
          "PRODUCT_AI_API_KEY": "test", "PRODUCT_AI_API_STYLE": "chat_completions",
          "PRODUCT_PREPARATION_ENABLED": "true"}


class ProcessingResponseRecoveryTests(TestCase):
    def test_connection_retry_reuses_idempotency_key_and_has_a_finite_budget(self):
        for succeeds in (True, False):
            with self.subTest(succeeds=succeeds), TemporaryDirectory() as directory:
                source = Path(directory) / "source.jpg"
                Image.new("RGB", (32, 32), "white").save(source)
                responses = [HttpRequestError("connection closed"), (
                    {"output_text": json.dumps(semantic_extraction())} if succeeds
                    else HttpRequestError("connection closed again")
                )]
                with patch("app.product_processing.vision_request_slot"), patch(
                    "app.product_processing.http_json", side_effect=responses,
                ) as request, patch("app.product_processing.time.sleep"):
                    if succeeds:
                        extract_product([source], CONFIG)
                    else:
                        with self.assertRaisesRegex(ValueError, "一次连接重试"):
                            extract_product([source], CONFIG)
                self.assertEqual(request.call_count, 2)
                keys = [call.kwargs["idempotency_key"] for call in request.call_args_list]
                self.assertEqual(keys[0], keys[1])
                self.assertTrue(keys[0])

    def test_complete_root_schema_preserves_field_names_and_language_siblings(self):
        for template in ("amazon-us-v1", "miaoshou-crossborder-v1", "douyin-miaoshou-v1"):
            with self.subTest(template=template):
                schema = extraction_response_schema(template, with_preparation=True)
                preparation = schema["properties"]["preparation"]["properties"]
                self.assertIn("subject", schema["properties"])
                self.assertIn("title", preparation["publication"]["properties"])
                for name in ("retrieval", "detail_plans"):
                    self.assertEqual(set(preparation[name]["properties"]), {"en", "zh-CN"})
                    self.assertIn("zh-CN", preparation[name]["required"])
                    self.assertNotIn("zh-CN", preparation[name]["properties"]["en"]["properties"])

                def check(value):
                    if isinstance(value, dict):
                        if value.get("type") == "object":
                            self.assertIs(value["additionalProperties"], False)
                            self.assertEqual(value["required"], list(value["properties"]))
                        self.assertNotIn("prefixItems", value)
                        for child in value.values():
                            check(child)
                    elif isinstance(value, list):
                        for child in value:
                            check(child)
                check(schema)

    def test_malformed_output_is_reextracted_once_without_synthesizing_facts(self):
        for invalid in ('{"preparation":{"detail_plans":{', json.dumps({"subject": {}})):
            with self.subTest(invalid=invalid), TemporaryDirectory() as directory:
                source = Path(directory) / "source.jpg"
                Image.new("RGB", (32, 32), "white").save(source)
                with patch("app.product_processing.vision_request_slot"), patch(
                    "app.product_processing.http_json", side_effect=[
                        {"output_text": invalid},
                        {"output_text": json.dumps(semantic_extraction())},
                    ],
                ) as request:
                    result = extract_product([source], CONFIG)
                self.assertEqual(request.call_count, 2)
                self.assertEqual(result["facts"]["dimensions_mm"], [75, 62, 65])
                self.assertEqual(len(result["diagnostics"]["requests"]), 2)
                correction = request.call_args.kwargs["payload"]["messages"][0]["content"][-1]["text"]
                self.assertIn("ORIGINAL images", correction)
                self.assertNotIn(invalid, correction)

    def test_bad_output_budget_is_finite_and_multiple_products_are_not_retried(self):
        for response, count in (({"output_text": '{"subject":'}, 2),
                                ({"output_text": '{"same_product":false}'}, 1)):
            with self.subTest(response=response), TemporaryDirectory() as directory:
                source = Path(directory) / "source.jpg"
                Image.new("RGB", (32, 32), "white").save(source)
                with patch("app.product_processing.vision_request_slot"), patch(
                    "app.product_processing.http_json", return_value=response,
                ) as request, self.assertRaises(ValueError):
                    extract_product([source], CONFIG)
                self.assertEqual(request.call_count, count)

    def test_explicit_schema_rejection_uses_json_mode_once(self):
        with TemporaryDirectory() as directory:
            source = Path(directory) / "source.jpg"
            Image.new("RGB", (32, 32), "white").save(source)
            modes = []

            def respond(*args, **kwargs):
                modes.append(kwargs["payload"]["response_format"]["type"])
                if len(modes) == 1:
                    raise HttpRequestError("Unsupported response_format json_schema", status_code=400)
                return {"output_text": json.dumps(semantic_extraction())}

            with patch("app.product_processing.vision_request_slot"), patch(
                "app.product_processing.http_json", side_effect=respond,
            ):
                extract_product([source], CONFIG)
            self.assertEqual(modes, ["json_schema", "json_object"])
