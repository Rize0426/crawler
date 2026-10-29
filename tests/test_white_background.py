"""White main images must pass screening before replacing a published asset."""

import base64
import hashlib
from contextlib import nullcontext
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from PIL import Image, ImageDraw

from app.generation import images
from app.generation.rate_limit import ImageGenerationCancelled
from app.http_client import HttpRequestError


def encoded_image(background="white", size=(480, 480)):
    image = Image.new("RGB", size, background)
    draw = ImageDraw.Draw(image)
    draw.rectangle((size[0] // 4, size[1] // 4, size[0] * 3 // 4, size[1] * 3 // 4), fill="#181818")
    stream = BytesIO()
    image.save(stream, format="PNG")
    return base64.b64encode(stream.getvalue()).decode("ascii")


class WhiteBackgroundTests(TestCase):
    def setUp(self):
        self.config = {
            "AIHUB_IMAGE_BASE_URL": "https://image.test/v1",
            "AIHUB_IMAGE_API_KEY": "test", "AIHUB_TEXT_MODEL": "text",
            "AIHUB_IMAGE_MODEL": "gpt-image-2.5",
        }
        for name in ("image_request_slot", "record_image_service_success", "record_image_service_failure"):
            mock = patch.object(images, name, return_value=nullcontext())
            mock.start()
            self.addCleanup(mock.stop)

    def test_opaque_background_repair_uses_original_input_and_distinct_key_on_both_routes(self):
        for edits in (True, False):
            with self.subTest(edits=edits), TemporaryDirectory() as directory:
                root = Path(directory)
                source, output = root / "source.jpg", root / "white-main.jpg"
                Image.new("RGB", (80, 80), "orange").save(source)
                config = dict(self.config)
                if not edits:
                    config["AIHUB_BASE_URL"] = config.pop("AIHUB_IMAGE_BASE_URL")
                    config["AIHUB_API_KEY"] = config.pop("AIHUB_IMAGE_API_KEY")
                responses = [
                    {"data": [{"b64_json": value}]} if edits else
                    {"output": [{"type": "image_generation_call", "result": value}]}
                    for value in (encoded_image("black"), encoded_image())
                ]
                with patch.object(
                    images, "http_multipart_json" if edits else "http_json", side_effect=responses,
                ) as request:
                    result = images.generate_product_main_image(
                        config, "keep this exact product", output, source,
                        request_idempotency_key="stable-key",
                    )
                self.assertTrue(result["ok"], result)
                self.assertEqual(result["attempts"], 2)
                self.assertEqual(request.call_count, 2)
                first, repair = [call.kwargs for call in request.call_args_list]
                self.assertEqual(first["idempotency_key"], "stable-key")
                self.assertEqual(
                    repair["idempotency_key"],
                    hashlib.sha256(b"stable-key:white-background-repair-v1").hexdigest(),
                )
                if edits:
                    self.assertEqual(len(repair["files"]), 1)
                    self.assertEqual(repair["fields"]["model"], "gpt-image-2.5")
                    self.assertIn("including black and dark parts", repair["fields"]["prompt"])
                    self.assertEqual(result["upload_audit"]["files"][0]["original_name"], source.name)
                else:
                    content = repair["payload"]["input"][0]["content"]
                    self.assertEqual(len(content), 2)
                    self.assertEqual(content[1]["image_url"], images.data_url(source))
                self.assertFalse(result["background_repair"]["initial_check"]["passed"])
                self.assertTrue(result["background_repair"]["final_check"]["passed"])
                self.assertEqual([item["phase"] for item in result["model_attempts"]], ["initial", "background_repair"])
                with Image.open(output) as saved:
                    self.assertEqual(saved.getpixel((0, 0)), (255, 255, 255))
                    self.assertLess(max(saved.getpixel((240, 240))), 32)

    def test_second_bad_background_is_rejected_and_old_file_is_preserved(self):
        for background, size in (("black", (480, 480)), ("#777777", (480, 480)), ("black", (32, 16))):
            with self.subTest(background=background, size=size), TemporaryDirectory() as directory:
                root = Path(directory)
                source, output = root / "source.jpg", root / "white-main.jpg"
                Image.new("RGB", (80, 80), "white").save(source)
                Image.new("RGB", (480, 480), "white").save(output)
                old_bytes = output.read_bytes()
                with patch.object(images, "http_multipart_json", return_value={
                    "data": [{"b64_json": encoded_image(background, size)}],
                }) as request:
                    result = images.generate_product_main_image(self.config, "prompt", output, source)
                self.assertFalse(result["ok"])
                self.assertEqual(result["error_code"], "IMAGE_BACKGROUND_NOT_WHITE")
                self.assertEqual(request.call_count, 2)
                self.assertEqual(output.read_bytes(), old_bytes)
                self.assertFalse(result["background_repair"]["final_check"]["passed"])

    def test_dark_subject_on_white_passes_without_repair(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.jpg"
            Image.new("RGB", (80, 80), "black").save(source)
            with patch.object(images, "http_multipart_json", return_value={
                "data": [{"b64_json": encoded_image()}],
            }) as request:
                result = images.generate_product_main_image(self.config, "prompt", root / "out.jpg", source)
            self.assertTrue(result["ok"])
            self.assertTrue(result["background_check"]["passed"])
            self.assertNotIn("background_repair", result)
            request.assert_called_once()

    def test_success_after_retry_clears_old_error_and_records_attempt_duration(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.jpg"
            Image.new("RGB", (80, 80), "white").save(source)
            snapshots = []
            with patch.object(images, "http_multipart_json", side_effect=[
                HttpRequestError("temporary failure", status_code=503),
                {"data": [{"b64_json": encoded_image()}]},
            ]), patch.object(images.time, "sleep"):
                result = images.generate_product_main_image(
                    self.config, "prompt", root / "out.jpg", source,
                    progress_callback=snapshots.append,
                )
            self.assertTrue(result["ok"], result)
            self.assertEqual(result["attempts"], 2)
            self.assertEqual(snapshots[-1]["state"], "completed")
            self.assertEqual(snapshots[-1]["last_error"], "")
            self.assertGreaterEqual(snapshots[-1]["slot_wait_seconds"], 0)
            self.assertGreaterEqual(snapshots[-1]["request_elapsed_seconds"], 0)
            self.assertTrue(all(item["elapsed_seconds"] >= 0 for item in result["model_attempts"]))

    def test_repair_transport_failure_does_not_multiply_requests(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.jpg"
            Image.new("RGB", (80, 80), "white").save(source)
            with patch.object(images, "http_multipart_json", side_effect=[
                {"data": [{"b64_json": encoded_image("black")}]},
                HttpRequestError("unavailable", status_code=503),
            ]) as request, patch.object(images.time, "sleep") as sleep:
                result = images.generate_product_main_image(self.config, "prompt", root / "out.jpg", source)
            self.assertFalse(result["ok"])
            self.assertEqual(request.call_count, 2)
            self.assertEqual(result["attempts"], 2)
            self.assertFalse((root / "out.jpg").exists())
            sleep.assert_not_called()

    def test_authentication_error_never_triggers_background_repair(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.jpg"
            Image.new("RGB", (80, 80), "white").save(source)
            with patch.object(
                images, "http_multipart_json", side_effect=HttpRequestError("unauthorized", status_code=401),
            ) as request:
                result = images.generate_product_main_image(self.config, "prompt", root / "out.jpg", source)
            self.assertFalse(result["ok"])
            self.assertNotIn("background_repair", result)
            request.assert_called_once()

    def test_cancellation_after_failed_check_does_not_start_repair(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.jpg"
            Image.new("RGB", (80, 80), "white").save(source)
            cancelled = False

            def progress(snapshot):
                nonlocal cancelled
                if snapshot.get("state") == "failed":
                    cancelled = True

            with patch.object(images, "http_multipart_json", return_value={
                "data": [{"b64_json": encoded_image("black")}],
            }) as request, self.assertRaises(ImageGenerationCancelled):
                images.generate_product_main_image(
                    self.config, "prompt", root / "out.jpg", source,
                    progress_callback=progress, cancel_check=lambda: cancelled,
                )
            request.assert_called_once()
