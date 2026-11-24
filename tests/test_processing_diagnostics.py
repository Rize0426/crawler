"""Offline coverage for request timing, correlation, failures and secret exclusion."""

import json
import logging
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import MagicMock, patch

from PIL import Image

from app.diagnostics import diagnostic_context, diagnostic_event, diagnostic_phase, diagnostic_request_url
from app.generation.rate_limit import image_request_slot
from app.generation.images import _image_progress_heartbeat
from app.http_client import HttpRequestError, http_json, http_multipart_json
from app.product_processing import _validated_extraction, extract_product, prepare_product
from tests.test_product_processing import extraction, semantic_extraction


def events(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


class ProcessingDiagnosticsTests(TestCase):
    def test_complete_json_can_have_prose_or_fences_without_another_request(self):
        for wrapper in ("Here is the result:\n{}\nDone.", "```JSON\n{}\n```"):
            with self.subTest(wrapper=wrapper):
                raw = wrapper.format(json.dumps(semantic_extraction(), ensure_ascii=False))
                facts = _validated_extraction({"output_text": raw}, 1)
                self.assertEqual(facts.product_name, semantic_extraction()["product_name"])

    def test_malformed_json_is_saved_but_never_repaired_by_guessing(self):
        with TemporaryDirectory() as directory:
            trace = Path(directory) / "trace.jsonl"
            raw = '{"product_name":"private-product",'
            with diagnostic_context(trace_path=trace), self.assertRaisesRegex(ValueError, "EXTRACTION_JSON_INVALID"):
                _validated_extraction({"id": "invalid-json", "output_text": raw}, 1)
            record = events(trace)[-1]
            self.assertEqual(record["reason"], "invalid_json")
            self.assertNotIn("private-product", trace.read_text())
            artifact = json.loads((trace.parent / record["failure_artifact"]).read_text(encoding="utf-8"))
            self.assertEqual(artifact["raw_output_text"], raw)
            self.assertGreater(artifact["errors"][0]["column"], 0)

    def test_truncated_json_has_a_specific_user_error(self):
        with self.assertRaisesRegex(ValueError, "输出被截断"):
            _validated_extraction({"choices": [{"finish_reason": "length",
                "message": {"content": '{"same_product":'}}]}, 1)

    def test_evidence_aliases_do_not_weaken_required_evidence(self):
        for kind, printed in (("OCR", True), ("text", True), ("image", False), ("visual_observation", False)):
            with self.subTest(kind=kind):
                raw = semantic_extraction()
                evidence = raw["features"][0]["evidence"][0]
                evidence["kind"] = kind
                evidence["text"] = "底座包含骨头造型按键" if printed else ""
                facts = _validated_extraction({"output_text": json.dumps(raw)}, 1)
                self.assertEqual(facts.features[0].evidence[0].kind, "printed" if printed else "visual")
                evidence["text" if printed else "observation"] = ""
                with self.assertRaises(ValueError):
                    _validated_extraction({"output_text": json.dumps(raw)}, 1)

    def test_json_mode_compatibility_fallback_is_narrow(self):
        config = {"PRODUCT_AI_BASE_URL": "https://product.invalid/v1/chat/completions",
                  "PRODUCT_AI_API_KEY": "test", "PRODUCT_AI_API_STYLE": "chat_completions"}
        for message, status, fallback in (
            ("Unsupported response_format json_object", 400, True),
            ("unsupported text.format json_object", 422, True),
            ("invalid model", 400, False), ("Unauthorized response_format", 401, False),
        ):
            with self.subTest(message=message), TemporaryDirectory() as directory:
                path = Path(directory) / "source.jpg"
                Image.new("RGB", (32, 32), "white").save(path)
                with patch("app.product_processing.vision_request_slot"), patch(
                    "app.product_processing.http_json",
                    side_effect=[HttpRequestError(message, status_code=status),
                                 {"output_text": json.dumps(semantic_extraction())}],
                ) as request:
                    if fallback:
                        extract_product([path], config)
                        self.assertEqual(request.call_count, 2)
                        self.assertIn("response_format", request.call_args_list[0].kwargs["payload"])
                        self.assertNotIn("response_format", request.call_args_list[1].kwargs["payload"])
                    else:
                        with self.assertRaises(ValueError):
                            extract_product([path], config)
                        request.assert_called_once()

    def test_recognition_schema_diagnostics_preserve_field_paths_without_response_content(self):
        with TemporaryDirectory() as directory:
            trace = Path(directory) / "trace.jsonl"
            payload = semantic_extraction()
            payload["dominant_color"] = {"private-response": "private-value"}
            with diagnostic_context(trace_path=trace), self.assertRaises(ValueError):
                _validated_extraction({"id": "recognition-test-id", "output_text": json.dumps(payload)}, 1)
            record = next(item for item in events(trace) if item["event"] == "recognition_validation_failed")
            self.assertEqual(record["response_id"], "recognition-test-id")
            self.assertIn({"field": "dominant_color", "type": "string_type", "message": "Input should be a valid string"}, record["errors"])
            self.assertNotIn("private-response", trace.read_text())
            self.assertNotIn("private-value", trace.read_text())
            artifact = json.loads((trace.parent / record["failure_artifact"]).read_text(encoding="utf-8"))
            self.assertEqual(artifact["parsed_extraction"], payload)
            self.assertEqual(json.loads(artifact["raw_output_text"]), payload)

    def test_action_sequence_quote_review_preserves_original_data_without_logging_content(self):
        for printed in (False, True):
            with self.subTest(printed=printed), TemporaryDirectory() as directory:
                trace = Path(directory) / "trace.jsonl"
                payload = semantic_extraction()
                step = payload["action_sequences"][0]["steps"][0]
                if printed:
                    step["evidence"][0].update(kind="printed", text="private-unsupported-quote")
                else:
                    step["caption"] = "private-unsupported-caption"
                with diagnostic_context(trace_path=trace):
                    facts = _validated_extraction({"id": "action-test", "output_text": json.dumps(payload)}, 1)
                record = events(trace)[-1]
                self.assertEqual(record["event"], "recognition_review_required")
                self.assertEqual(record["field"], "actions")
                self.assertEqual(record["reason"], "source_quote_mismatch")
                self.assertEqual(record["issue_count"], 1)
                self.assertNotIn("private-unsupported", trace.read_text())
                self.assertTrue(any("需人工确认" in issue.reason for issue in facts.review_issues))
                self.assertEqual(facts.action_sequences[0].steps[0].caption, step["caption"])
                self.assertEqual(facts.action_sequences[0].steps[0].evidence[0].text, step["evidence"][0]["text"])

    def test_extraction_returns_action_review_instead_of_user_facing_failure(self):
        with TemporaryDirectory() as directory:
            source = Path(directory) / "source.jpg"
            Image.new("RGB", (64, 64), "white").save(source)
            payload = semantic_extraction()
            payload["action_sequences"][0]["steps"][0]["caption"] = "unsupported"
            with patch("app.product_processing.vision_request_slot"), patch(
                "app.product_processing.http_json", return_value={"output_text": json.dumps(payload)},
            ) as request:
                result = extract_product([source], {"AIHUB_IMAGE_BASE_URL": "https://images.example/v1", "AIHUB_IMAGE_API_KEY": "test"})
            request.assert_called_once()
            self.assertEqual(result["facts"]["action_sequences"][0]["steps"][0]["caption"], "unsupported")
            self.assertTrue(any("需人工确认" in issue["reason"] for issue in result["facts"]["review_issues"]))

    def test_validation_artifact_failure_does_not_hide_validation_error(self):
        with TemporaryDirectory() as directory:
            trace = Path(directory) / "trace.jsonl"
            payload = semantic_extraction()
            payload["dominant_color"] = {}
            with diagnostic_context(trace_path=trace), patch("app.diagnostics.save_json", side_effect=OSError), self.assertRaisesRegex(
                ValueError, "valid string",
            ):
                _validated_extraction({"output_text": json.dumps(payload)}, 1)
            self.assertIsNone(events(trace)[-1]["failure_artifact"])

    def test_request_url_preserves_port_and_path_without_credentials_or_query(self):
        self.assertEqual(
            diagnostic_request_url("https://user:private@images.example:8443/v1/images/edits?key=private#private"),
            "https://images.example:8443/v1/images/edits",
        )
        self.assertEqual(diagnostic_request_url("https://[::1]:8443/v1/responses"), "https://[::1]:8443/v1/responses")

    def test_image_full_endpoint_is_not_duplicated_and_logged_url_is_sanitized(self):
        from app.generation.images import generate_product_main_image

        for full_endpoint in (False, True):
            with self.subTest(full_endpoint=full_endpoint), TemporaryDirectory() as directory:
                root = Path(directory)
                source = root / "source.jpg"
                Image.new("RGB", (64, 64), "white").save(source)
                route = "/v1/images/edits" if full_endpoint else "/v1/"
                base = f"https://user:private-password@images.example:8443{route}?key=private-query"
                trace = root / "trace.jsonl"
                with diagnostic_context(trace_path=trace), patch(
                    "app.generation.images.http_multipart_json", side_effect=HttpRequestError('HTTP 404: {"detail":"Not Found"}', status_code=404),
                ) as request, patch("app.generation.images.time.sleep") as sleep, patch(
                    "app.generation.images.record_image_service_failure",
                ) as failure:
                    result = generate_product_main_image({
                        "AIHUB_IMAGE_BASE_URL": base, "AIHUB_IMAGE_API_KEY": "private-api-key",
                        "AIHUB_TEXT_MODEL": "text", "AIHUB_IMAGE_MODEL": "image",
                    }, "private-prompt", root / "main.jpg", source)
                request.assert_called_once()
                self.assertEqual(request.call_args.args[0], "https://user:private-password@images.example:8443/v1/images/edits?key=private-query")
                self.assertEqual(result["request_url"], "https://images.example:8443/v1/images/edits")
                sleep.assert_not_called()
                failure.assert_not_called()
                recorded = next(item for item in events(trace) if item["event"] == "image_attempt_finished")
                self.assertEqual(recorded["request_url"], result["request_url"])
                self.assertFalse(recorded["transient"])
                self.assertFalse(recorded["will_retry"])
                for secret in ("private-password", "private-query", "private-api-key", "private-prompt"):
                    self.assertNotIn(secret, trace.read_text())

    def test_recognition_non_object_response_is_a_recorded_validation_failure(self):
        with TemporaryDirectory() as directory:
            trace = Path(directory) / "trace.jsonl"
            with diagnostic_context(trace_path=trace), self.assertRaisesRegex(ValueError, "JSON object"):
                _validated_extraction({"output_text": "[]"}, 1)
            self.assertEqual(events(trace)[-1]["reason"], "expected_object")

    def test_image_protocol_failure_saves_response_without_logging_private_values(self):
        from app.generation.images import generate_product_main_image

        with TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.jpg"
            Image.new("RGB", (64, 64), "white").save(source)
            trace = root / "trace.jsonl"
            payload = {"data": [{"unexpected": "https://cdn.invalid/image?token=private-token"}]}
            with diagnostic_context(trace_path=trace), patch(
                "app.generation.images.http_multipart_json", return_value=payload,
            ) as request, patch("app.generation.images.image_request_slot"), patch(
                "app.generation.images.time.sleep",
            ) as sleep:
                result = generate_product_main_image({
                    "AIHUB_IMAGE_BASE_URL": "https://image.invalid/v1", "AIHUB_IMAGE_API_KEY": "private-key",
                    "AIHUB_TEXT_MODEL": "text", "AIHUB_IMAGE_MODEL": "image",
                }, "private-prompt", root / "main.jpg", source)
            self.assertFalse(result["ok"])
            request.assert_called_once()
            sleep.assert_not_called()
            record = next(item for item in events(trace) if item["event"] == "image_response_invalid")
            artifact = json.loads((root / record["failure_artifact"]).read_text())
            self.assertEqual(artifact["response"], payload)
            self.assertEqual(record["data_item_keys"], ["unexpected"])
            self.assertNotIn("private-token", trace.read_text())

    def test_http_open_read_decode_and_correlation_are_recorded_without_content(self):
        for multipart in (False, True):
            with self.subTest(multipart=multipart), TemporaryDirectory() as directory:
                root = Path(directory)
                trace = root / "trace.jsonl"
                source = root / "source.jpg"
                Image.new("RGB", (12, 12), "white").save(source)
                response = MagicMock()
                response.__enter__.return_value.status = 200
                response.__enter__.return_value.headers = {"x-request-id": "upstream-test-id"}
                response.__enter__.return_value.read.return_value = json.dumps({
                    "id": "response-test-id", "content": "private-response",
                    "usage": {"input_tokens": 12, "output_tokens": 4, "total_tokens": 16,
                              "private_metadata": "private-usage"},
                }).encode()
                with diagnostic_context(trace_path=trace, batch_id="batch-55", import_id="import-55"), patch(
                    "app.http_client.urlopen", return_value=response,
                ):
                    if multipart:
                        result = http_multipart_json(
                            "https://user:private-url-secret@gateway.example/v1/images/edits?key=private-query",
                            fields={"model": "image-model", "prompt": "private-prompt"},
                            files=[("image[]", source)], api_key="private-api-key", retries=0,
                        )
                    else:
                        result = http_json(
                            "https://user:private-url-secret@gateway.example/v1/chat/completions?key=private-query",
                            payload={"model": "text-model", "messages": ["private-prompt"]},
                            api_key="private-api-key", retries=0,
                        )
                self.assertEqual(result["id"], "response-test-id")
                recorded = events(trace)
                self.assertTrue(all(item["batch_id"] == "batch-55" for item in recorded))
                finished = {
                    item["phase"]: item for item in recorded if item["event"] == "phase_finished"
                }
                self.assertEqual(set(finished), {"http_open", "http_read", "http_decode", "http_request"})
                self.assertEqual(finished["http_request"]["upstream_request_id"], "upstream-test-id")
                self.assertEqual(finished["http_request"]["response_id"], "response-test-id")
                self.assertEqual(finished["http_request"]["api_host"], "gateway.example")
                self.assertEqual(finished["http_request"]["usage"], {
                    "input_tokens": 12, "output_tokens": 4, "total_tokens": 16,
                })
                self.assertGreater(finished["http_request"]["request_bytes"], 0)
                self.assertGreater(finished["http_read"]["response_bytes"], 0)
                self.assertTrue(all(item["elapsed_seconds"] >= 0 for item in finished.values()))
                text = trace.read_text()
                for private in ("private-api-key", "private-prompt", "private-response", "private-query", "private-url-secret", "private-usage"):
                    self.assertNotIn(private, text)

    def test_timeout_is_attributed_to_open_or_read_and_survives_failure(self):
        for during_read in (False, True):
            with self.subTest(during_read=during_read), TemporaryDirectory() as directory:
                trace = Path(directory) / "trace.jsonl"
                response = MagicMock()
                response.__enter__.return_value.read.side_effect = TimeoutError("private-error")
                with diagnostic_context(trace_path=trace, import_id="slow-import"), patch(
                    "app.http_client.urlopen",
                    return_value=response, side_effect=None if during_read else TimeoutError("private-error"),
                ):
                    with self.assertRaises(HttpRequestError):
                        http_json("https://gateway.example/v1/responses", retries=0)
                failures = [
                    item for item in events(trace) if item.get("outcome") == "failed"
                ]
                self.assertEqual(
                    {item["phase"] for item in failures},
                    {"http_request", "http_read" if during_read else "http_open"},
                )
                self.assertTrue(all(item["error_type"] == "TimeoutError" for item in failures))
                self.assertNotIn("private-error", trace.read_text())

    def test_phase_timings_and_context_reset_on_exception(self):
        with TemporaryDirectory() as directory:
            trace = Path(directory) / "trace.jsonl"
            with diagnostic_context(trace_path=trace, import_id="outer"):
                with self.assertRaises(RuntimeError), diagnostic_context(import_id="inner"):
                    with diagnostic_phase(logging.getLogger(__name__), "work"):
                        raise RuntimeError("private-error")
                diagnostic_event(logging.getLogger(__name__), "after_failure")
            records = events(trace)
            self.assertEqual(records[0]["import_id"], "inner")
            self.assertEqual(records[1]["outcome"], "failed")
            self.assertEqual(records[2]["import_id"], "outer")

    def test_duration_uses_monotonic_time(self):
        with TemporaryDirectory() as directory:
            trace = Path(directory) / "trace.jsonl"
            with diagnostic_context(trace_path=trace), patch(
                "app.diagnostics.time.monotonic", side_effect=[10.0, 14.25],
            ):
                with diagnostic_phase(logging.getLogger(__name__), "work"):
                    pass
            self.assertEqual(events(trace)[-1]["elapsed_seconds"], 4.25)

    def test_heartbeat_separates_slot_wait_from_network_request(self):
        for requesting in (False, True):
            with self.subTest(requesting=requesting):
                stopped = MagicMock()
                stopped.wait.side_effect = [False, True]
                request_started = MagicMock()
                request_started.is_set.return_value = requesting
                snapshots = []
                with patch("app.generation.images.threading.Event", return_value=stopped), patch(
                    "app.generation.images.threading.Thread",
                ) as thread, patch(
                    "app.generation.images.time.monotonic", side_effect=[100.0, 115.0, 115.0],
                ):
                    thread.return_value.start.side_effect = lambda: thread.call_args.kwargs["target"]()
                    with _image_progress_heartbeat(
                        snapshots.append, 1, 3, request_started, [110.0] if requesting else [],
                    ):
                        pass
                self.assertEqual(len(snapshots), 1)
                self.assertEqual(snapshots[0]["request_elapsed_seconds"], 5 if requesting else 0)
                self.assertEqual(snapshots[0]["slot_wait_seconds"], 10 if requesting else 15)
                self.assertEqual(snapshots[0]["attempt_elapsed_seconds"], 15)

    def test_slot_wait_finishes_before_request_and_slot_remains_held(self):
        state = {"held": False}

        @contextmanager
        def slot(**kwargs):
            state["held"] = True
            try:
                yield
            finally:
                state["held"] = False

        with TemporaryDirectory() as directory:
            trace = Path(directory) / "trace.jsonl"
            with diagnostic_context(trace_path=trace), patch(
                "app.generation.rate_limit._image_request_slot", side_effect=slot,
            ):
                with image_request_slot():
                    self.assertTrue(state["held"])
                    self.assertEqual(events(trace)[-1]["phase"], "image_slot_wait")
                    self.assertEqual(events(trace)[-1]["event"], "phase_finished")
            self.assertFalse(state["held"])

    def test_processing_failure_and_retry_keep_trace_and_cache_events(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "input.jpg"
            Image.new("RGB", (80, 80), "white").save(source)
            folder = root / "prepared"
            with patch("app.product_processing.extract_product", return_value={
                "facts": extraction(), "model": "test-model",
            }) as extract, patch(
                "app.product_processing.generate_product_main_image", return_value={"ok": False, "attempts": 1},
            ):
                with self.assertRaises(ValueError):
                    prepare_product([source], folder, {})
            trace = folder / "processing-diagnostics.jsonl"
            self.assertEqual(events(trace)[-1]["phase"], "product_processing")
            self.assertEqual(events(trace)[-1]["outcome"], "failed")

            def generate(config, prompt, output, reference, **kwargs):
                Image.new("RGB", (480, 480), "white").save(output)
                return {"ok": True, "attempts": 1}

            with patch("app.product_processing.extract_product", side_effect=AssertionError("cached")), patch(
                "app.product_processing.generate_product_main_image", side_effect=generate,
            ):
                prepare_product([source], folder, {})
            self.assertEqual(extract.call_count, 1)
            self.assertIn("recognition_cache_hit", [item["event"] for item in events(trace)])
            self.assertEqual(events(trace)[-1]["outcome"], "succeeded")

    def test_product_image_failure_surfaces_endpoint_diagnosis_and_keeps_cache(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "input.jpg"
            Image.new("RGB", (80, 80), "white").save(source)
            folder = root / "prepared"
            result = {
                "ok": False, "attempts": 1, "error_code": "IMAGE_ENDPOINT_NOT_FOUND",
                "error": "HTTP 404: check AIHUB_IMAGE_BASE_URL",
                "request_url": "https://images.example/v1/images/edits",
            }
            with patch("app.product_processing.extract_product", return_value={
                "facts": extraction(), "model": "test-model",
            }), patch("app.product_processing.generate_product_main_image", return_value=result):
                with self.assertRaisesRegex(ValueError, "PRODUCT_MAIN_FAILED: .*IMAGE_ENDPOINT_NOT_FOUND.*HTTP 404.*request_url=https://images.example/v1/images/edits"):
                    prepare_product([source], folder, {})
            self.assertTrue((folder / "extraction.json").is_file())
            self.assertTrue((folder / "draft.json").is_file())
            self.assertEqual(json.loads((folder / "image-result.json").read_text(encoding="utf-8")), result)
