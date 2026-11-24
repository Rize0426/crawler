from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image

from app.config import image_api_connection, vision_description_models
from app.http_client import HttpRequestError
from app.vision.contracts import VisionTransientFailure
from app.vision.generated_subject import (
    DETAIL_SUBJECT_SLOTS,
    _subject_review_connection,
    review_generated_feature_subject,
    review_generated_product_subjects,
)


class SubjectReviewConnectionTests(unittest.TestCase):
    def _config(self, **overrides):
        return {
            "AIHUB_SUBJECT_REVIEW_PROVIDER": "product_processing",
            "AIHUB_PRODUCT_PROCESSING_BASE_URL": "https://processing.test/v1",
            "AIHUB_PRODUCT_PROCESSING_API_KEY": "processing-key",
            "AIHUB_PRODUCT_PROCESSING_MODEL": "gpt-5.6-terra",
            "AIHUB_PRODUCT_PROCESSING_API_STYLE": "chat_completions",
            "AIHUB_IMAGE_BASE_URL": "https://images.test/v1",
            "AIHUB_IMAGE_API_KEY": "image-key",
            "AIHUB_VISION_PRIMARY_MODEL": "vision-primary",
            "AIHUB_VISION_FALLBACK_MODEL": "vision-fallback",
            "AIHUB_VISION_RETRIES": "0",
            **overrides,
        }

    def _response(self):
        return {
            "id": "review-response",
            "choices": [{"message": {"content": json.dumps({
                "slots": [{
                    "slot": slot, "target_subject_visible": True,
                    "identity_confidence": 0.99, "major_structure_match": True,
                    "reference_product_intrusion": False, "subject_replaced": False,
                    "state_evidence_match": True, "reason": "same product",
                } for slot in DETAIL_SUBJECT_SLOTS],
                "target_subject_visible": True, "identity_confidence": 0.99,
                "subject_completeness": 0.99, "reference_product_intrusion": False,
                "subject_replaced": False, "reason": "same product",
            })}}],
        }

    def test_product_processing_endpoint_and_protocol_inference(self):
        for base, style, expected_style in (
            ("https://processing.test/v1", "", "responses"),
            ("https://processing.test/v1/", "chat_completions", "chat_completions"),
            ("https://processing.test/v1/chat/completions/", "", "chat_completions"),
            ("https://processing.test/v1/responses", "", "responses"),
            ("https://processing.test/v1/chat/completions", "chat_completions", "chat_completions"),
        ):
            with self.subTest(base=base, style=style):
                endpoint, key, models, actual_style = _subject_review_connection(self._config(
                    AIHUB_PRODUCT_PROCESSING_BASE_URL=base,
                    AIHUB_PRODUCT_PROCESSING_API_STYLE=style,
                ))
                suffix = "chat/completions" if expected_style == "chat_completions" else "responses"
                self.assertEqual(endpoint, f"https://processing.test/v1/{suffix}")
                self.assertEqual(key, "processing-key")
                self.assertEqual(models, ("gpt-5.6-terra",))
                self.assertEqual(actual_style, expected_style)

    def test_product_processing_without_dedicated_connection_reuses_image_service(self):
        endpoint, key, models, style = _subject_review_connection(self._config(
            AIHUB_PRODUCT_PROCESSING_BASE_URL="", AIHUB_PRODUCT_PROCESSING_API_KEY="",
            AIHUB_PRODUCT_PROCESSING_MODEL="", AIHUB_PRODUCT_PROCESSING_API_STYLE="",
        ))
        self.assertEqual((endpoint, key, models, style), (
            "https://images.test/v1/responses", "image-key", ("gpt-5.6-terra",), "responses",
        ))

    def test_invalid_configuration_does_not_fall_back_to_other_credentials(self):
        for overrides in (
            {"AIHUB_PRODUCT_PROCESSING_BASE_URL": ""},
            {"AIHUB_PRODUCT_PROCESSING_API_KEY": ""},
            {"AIHUB_PRODUCT_PROCESSING_API_STYLE": "invalid"},
            {"AIHUB_PRODUCT_PROCESSING_BASE_URL": "https://processing.test/v1/responses"},
            {"AIHUB_SUBJECT_REVIEW_PROVIDER": "invalid"},
            {"AIHUB_PRODUCT_PROCESSING_BASE_URL": "", "AIHUB_PRODUCT_PROCESSING_API_KEY": "",
             "AIHUB_IMAGE_BASE_URL": "", "AIHUB_IMAGE_API_KEY": ""},
        ):
            with self.subTest(overrides=overrides), self.assertRaises(ValueError):
                _subject_review_connection(self._config(**overrides))

    def test_legacy_provider_retains_vision_primary_and_fallback(self):
        for provider in (None, "", "vision"):
            with self.subTest(provider=provider):
                config = self._config(AIHUB_SUBJECT_REVIEW_PROVIDER=provider or "")
                if provider is None:
                    del config["AIHUB_SUBJECT_REVIEW_PROVIDER"]
                self.assertEqual(_subject_review_connection(config), (
                    "https://images.test/v1/responses", "image-key",
                    ("vision-primary", "vision-fallback"), "responses",
                ))

    def test_new_provider_does_not_change_image_or_general_vision_configuration(self):
        config = self._config()
        self.assertEqual(image_api_connection(config), ("https://images.test/v1", "image-key"))
        self.assertEqual(vision_description_models(config), ("vision-primary", "vision-fallback"))

    def test_both_review_paths_send_product_processing_credentials_and_protocol(self):
        for reviewer in (review_generated_product_subjects, review_generated_feature_subject):
            for style in ("responses", "chat_completions"):
                with self.subTest(reviewer=reviewer.__name__, style=style), tempfile.TemporaryDirectory() as directory:
                    root = Path(directory)
                    main, action, reference = (root / name for name in ("main.jpg", "action.jpg", "reference.jpg"))
                    for path in (main, action, reference):
                        Image.new("RGB", (80, 80), "white").save(path)
                    arguments = dict(original_image=main, reference_images=[reference],
                                     config=self._config(AIHUB_PRODUCT_PROCESSING_API_STYLE=style),
                                     destination=root / "audit.json")
                    if reviewer is review_generated_product_subjects:
                        arguments.update(generated_images={slot: main for slot in DETAIL_SUBJECT_SLOTS},
                                         action_reference_images=[action], action_reference_facts=["press"])
                    else:
                        arguments.update(generated_image=main, generation_round=1)
                    with patch("app.vision.generated_subject.http_json", return_value=self._response()) as request, patch(
                        "app.vision.generated_subject.vision_request_slot",
                    ):
                        audit = reviewer(**arguments)
                    request.assert_called_once()
                    suffix = "chat/completions" if style == "chat_completions" else "responses"
                    self.assertEqual(request.call_args.args[0], f"https://processing.test/v1/{suffix}")
                    self.assertEqual(request.call_args.kwargs["api_key"], "processing-key")
                    payload = request.call_args.kwargs["payload"]
                    self.assertEqual(payload["model"], "gpt-5.6-terra")
                    message_key = "messages" if style == "chat_completions" else "input"
                    self.assertNotIn("input" if message_key == "messages" else "messages", payload)
                    content = payload[message_key][0]["content"]
                    self.assertEqual(len(content), 6 if reviewer is review_generated_product_subjects else 4)
                    self.assertEqual(content[0]["type"], "text" if style == "chat_completions" else "input_text")
                    for item in content[1:]:
                        if style == "chat_completions":
                            self.assertEqual(item["type"], "image_url")
                            self.assertTrue(item["image_url"]["url"].startswith("data:image/"))
                            self.assertIn(item["image_url"]["detail"], ("high", "low"))
                        else:
                            self.assertEqual(item["type"], "input_image")
                    self.assertEqual(audit["model"], "gpt-5.6-terra")
                    if reviewer is review_generated_product_subjects:
                        self.assertEqual(audit["provider"], "product_processing")
                        self.assertEqual(audit["api_host"], "processing.test")
                        self.assertEqual(audit["api_style"], style)
                        self.assertTrue(all(item["passed"] for item in audit["slots"].values()))
                    else:
                        self.assertTrue(audit["passed"])
                    saved = json.loads((root / "audit.json").read_text(encoding="utf-8"))
                    self.assertEqual(saved, audit)
                    self.assertNotIn("processing-key", json.dumps(saved))

    def test_service_failure_retries_only_processing_model_and_never_vision_fallback(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            main = root / "main.jpg"
            Image.new("RGB", (80, 80), "white").save(main)
            error = HttpRequestError("upstream unavailable", status_code=503, retry_after=45)
            with patch("app.vision.generated_subject.http_json", side_effect=error) as request, patch(
                "app.vision.generated_subject.vision_request_slot",
            ), self.assertRaises(VisionTransientFailure) as caught:
                review_generated_product_subjects(
                    original_image=main, generated_images={slot: main for slot in DETAIL_SUBJECT_SLOTS},
                    reference_images=[], config=self._config(AIHUB_VISION_RETRIES="1"),
                    destination=root / "audit.json",
                )
            self.assertEqual(request.call_count, 2)
            self.assertEqual(caught.exception.retry_after, 45)
            for call in request.call_args_list:
                self.assertEqual(call.kwargs["payload"]["model"], "gpt-5.6-terra")
                self.assertEqual(call.kwargs["api_key"], "processing-key")
            audit = json.loads((root / "audit.json").read_text(encoding="utf-8"))
            self.assertFalse(audit["available"])
            self.assertNotIn("slots", audit)
            self.assertEqual(audit["provider"], "product_processing")
            self.assertEqual(audit["attempts"][0]["status_code"], 503)

    def test_invalid_configuration_persists_unavailable_audit_without_http_request(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            main = root / "main.jpg"
            Image.new("RGB", (80, 80), "white").save(main)
            with patch("app.vision.generated_subject.http_json") as request, self.assertRaises(VisionTransientFailure):
                review_generated_product_subjects(
                    original_image=main, generated_images={slot: main for slot in DETAIL_SUBJECT_SLOTS},
                    reference_images=[], config=self._config(AIHUB_PRODUCT_PROCESSING_API_KEY=""),
                    destination=root / "audit.json",
                )
            request.assert_not_called()
            audit = json.loads((root / "audit.json").read_text(encoding="utf-8"))
            self.assertFalse(audit["available"])
            self.assertNotIn("slots", audit)
            self.assertIn("成对", audit["reason"])


if __name__ == "__main__":
    unittest.main()
