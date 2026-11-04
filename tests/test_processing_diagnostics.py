"""Offline coverage for request timing, correlation, failures and secret exclusion."""

import json
import logging
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import MagicMock, patch

from PIL import Image

from app.diagnostics import diagnostic_context, diagnostic_event, diagnostic_phase
from app.generation.rate_limit import image_request_slot
from app.generation.images import _image_progress_heartbeat
from app.http_client import HttpRequestError, http_json, http_multipart_json
from app.product_processing import _validated_extraction, prepare_product
from tests.test_product_processing import extraction, semantic_extraction


def events(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


class ProcessingDiagnosticsTests(TestCase):
    def test_recognition_schema_diagnostics_preserve_field_paths_without_response_content(self):
        with TemporaryDirectory() as directory:
            trace = Path(directory) / "trace.jsonl"
            payload = semantic_extraction()
            payload["dominant_color"] = {"private-response": "private-value"}
            with diagnostic_context(trace_path=trace), self.assertRaises(ValueError):
                _validated_extraction({"id": "recognition-test-id", "output_text": json.dumps(payload)}, 1)
            record = next(item for item in events(trace) if item["event"] == "recognition_validation_failed")
            self.assertEqual(record["response_id"], "recognition-test-id")
            self.assertIn({"field": "dominant_color", "type": "string_type"}, record["errors"])
            self.assertNotIn("private-response", trace.read_text())
            self.assertNotIn("private-value", trace.read_text())

    def test_recognition_non_object_response_is_a_recorded_validation_failure(self):
        with TemporaryDirectory() as directory:
            trace = Path(directory) / "trace.jsonl"
            with diagnostic_context(trace_path=trace), self.assertRaisesRegex(ValueError, "JSON object"):
                _validated_extraction({"output_text": "[]"}, 1)
            self.assertEqual(events(trace)[-1]["reason"], "expected_object")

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
                self.assertGreater(finished["http_request"]["request_bytes"], 0)
                self.assertGreater(finished["http_read"]["response_bytes"], 0)
                self.assertTrue(all(item["elapsed_seconds"] >= 0 for item in finished.values()))
                text = trace.read_text()
                for private in ("private-api-key", "private-prompt", "private-response", "private-query", "private-url-secret"):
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
