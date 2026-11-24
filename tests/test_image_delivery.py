"""Standard URL delivery is bounded and does not charge again on download retry."""

import base64
from io import BytesIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import MagicMock, patch
from urllib.request import Request

from PIL import Image

from app.generation.image_delivery import (
    ImageDeliveryError, _ImageRedirects, _public_image_url, download_generated_image,
)
from app.generation.images import generate_product_main_image
from app.generation.rate_limit import ImageGenerationCancelled


def encoded_image(color="white"):
    stream = BytesIO()
    Image.new("RGB", (128, 128), color).save(stream, format="PNG")
    return base64.b64encode(stream.getvalue()).decode()


CONFIG = {"AIHUB_IMAGE_BASE_URL": "https://image.invalid/v1", "AIHUB_IMAGE_API_KEY": "private-key",
          "AIHUB_TEXT_MODEL": "text", "AIHUB_IMAGE_MODEL": "image", "AIHUB_IMAGE_RETRIES": "0"}


class ImageDeliveryTests(TestCase):
    def test_url_response_uses_existing_decode_and_white_checks(self):
        for color, expected in (("white", True), ("black", False)):
            with self.subTest(color=color), TemporaryDirectory() as directory:
                root = Path(directory)
                source = root / "source.jpg"
                Image.new("RGB", (64, 64), "white").save(source)
                with patch("app.generation.images.http_multipart_json", return_value={
                    "data": [{"url": "https://cdn.invalid/image?private-token"}],
                }) as generate, patch("app.generation.images.image_request_slot"), patch(
                    "app.generation.images.download_generated_image", return_value=encoded_image(color),
                ) as download:
                    result = generate_product_main_image(CONFIG, "prompt", root / "main.jpg", source)
                self.assertEqual(generate.call_count, 1 if expected else 2)
                self.assertEqual(download.call_count, 1 if expected else 2)
                download.assert_any_call("https://cdn.invalid/image?private-token",
                                         cancel_check=None, fake_ip_hosts=())
                self.assertEqual(result["ok"], expected)
                if expected:
                    self.assertEqual(result["delivery_format"], "url")
                    self.assertTrue(result["background_check"]["passed"])
                else:
                    self.assertEqual(result["error_code"], "IMAGE_BACKGROUND_NOT_WHITE")

    def test_failed_download_reuses_saved_receipt_without_another_paid_request(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.jpg"
            Image.new("RGB", (64, 64), "white").save(source)
            output = root / "main.jpg"
            with patch("app.generation.images.http_multipart_json", return_value={
                "data": [{"url": "https://cdn.invalid/image?private-token"}],
            }) as generate, patch("app.generation.images.image_request_slot"), patch(
                "app.generation.images.download_generated_image",
                side_effect=[ImageDeliveryError("download failed"), encoded_image()],
            ) as download:
                first = generate_product_main_image(CONFIG, "prompt", output, source,
                                                    request_idempotency_key="same-task")
                second = generate_product_main_image({**CONFIG, "IMAGE_DELIVERY_FAKE_IP_HOSTS": " CDN.INVALID. "},
                                                     "prompt", output, source,
                                                     request_idempotency_key="same-task")
            self.assertEqual(first["error_code"], "IMAGE_DELIVERY_FAILED")
            self.assertTrue(second["ok"])
            generate.assert_called_once()
            download.assert_called_with("https://cdn.invalid/image?private-token",
                                        cancel_check=None, fake_ip_hosts=("cdn.invalid",))
            self.assertIn("key", json.loads(output.with_suffix(".image-delivery.json").read_text()))

    def test_fake_ip_requires_explicit_exact_hostname(self):
        fake = [(2, 1, 6, "", ("198.18.0.144", 443))]
        url = "https://cdn.example/image?private-token"
        with patch("app.generation.image_delivery.socket.getaddrinfo", return_value=fake):
            self.assertEqual(_public_image_url(url, fake_ip_hosts=(" CDN.EXAMPLE. ",)), url)
            for host in ("", "*.example", "example", "other.example"):
                with self.subTest(host=host), self.assertRaises(ImageDeliveryError) as error:
                    _public_image_url(url, fake_ip_hosts=(host,))
                self.assertIn("IMAGE_DELIVERY_FAKE_IP_HOSTS", str(error.exception))
                self.assertNotIn("private-token", str(error.exception))
            with self.assertRaises(ImageDeliveryError):
                _public_image_url("https://198.18.0.144/image", fake_ip_hosts=("198.18.0.144",))

    def test_fake_ip_exception_never_allows_private_or_mixed_addresses(self):
        for address in ("127.0.0.1", "10.0.0.1", "192.168.1.1", "169.254.169.254",
                        "0.0.0.0", "::1", "fc00::1"):
            addresses = [(2, 1, 6, "", ("198.18.0.144", 443)), (2, 1, 6, "", (address, 443))]
            with self.subTest(address=address), patch(
                "app.generation.image_delivery.socket.getaddrinfo", return_value=addresses,
            ), self.assertRaises(ImageDeliveryError):
                _public_image_url("https://cdn.example/image", fake_ip_hosts=("cdn.example",))

    def test_redirects_recheck_fake_ip_hostname_and_scheme(self):
        fake = [(2, 1, 6, "", ("198.19.255.254", 443))]
        redirects = _ImageRedirects(("cdn.example",))
        request = Request("https://origin.example/image")
        with patch("app.generation.image_delivery.socket.getaddrinfo", return_value=fake):
            redirected = redirects.redirect_request(
                request, None, 302, "", {}, "https://cdn.example/image",
            )
            self.assertEqual(redirected.full_url, "https://cdn.example/image")
            for target in ("https://other.example/image", "http://cdn.example/image",
                           "https://cdn.example:8000/image", "https://user:secret@cdn.example/image"):
                with self.subTest(target=target), self.assertRaises(ImageDeliveryError):
                    redirects.redirect_request(request, None, 302, "", {}, target)

    def test_dns_failure_does_not_leak_signed_url(self):
        with patch("app.generation.image_delivery.socket.getaddrinfo", side_effect=OSError("secret")):
            with self.assertRaises(ImageDeliveryError) as error:
                _public_image_url("https://cdn.example/image?private-token")
        self.assertNotIn("secret", str(error.exception))
        self.assertNotIn("private-token", str(error.exception))

    def test_slow_active_download_gets_more_than_45_seconds(self):
        response = MagicMock()
        response.__enter__.return_value = response
        response.headers = {"Content-Type": "image/png"}
        response.read1.side_effect = [b"12345", b""]
        opener = MagicMock()
        opener.open.return_value = response
        for budget, expired in ((180, False), (45, True), (9999, True)):
            clock = [0, 60, 61, 62] if budget != 9999 else [0, 301, 302, 303]
            with self.subTest(budget=budget), patch(
                "app.generation.image_delivery._public_image_url", side_effect=lambda url, **kwargs: url,
            ), patch("app.generation.image_delivery.build_opener", return_value=opener), patch(
                "app.generation.image_delivery.time.monotonic", side_effect=clock,
            ):
                if expired:
                    with self.assertRaises(ImageDeliveryError):
                        download_generated_image("https://cdn.invalid/image", timeout_seconds=budget)
                else:
                    self.assertEqual(download_generated_image("https://cdn.invalid/image"),
                                     base64.b64encode(b"12345").decode())

    def test_receipt_from_different_request_is_not_reused(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.jpg"
            Image.new("RGB", (64, 64), "white").save(source)
            output = root / "main.jpg"
            output.with_suffix(".image-delivery.json").write_text(json.dumps({"key": "old", "url": "https://old.invalid"}))
            with patch("app.generation.images.http_multipart_json", return_value={
                "data": [{"b64_json": encoded_image()}],
            }) as generate, patch("app.generation.images.image_request_slot"):
                self.assertTrue(generate_product_main_image(CONFIG, "prompt", output, source,
                                                            request_idempotency_key="new-task")["ok"])
            generate.assert_called_once()

    def test_non_string_base64_is_a_protocol_failure(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.jpg"
            Image.new("RGB", (64, 64), "white").save(source)
            with patch("app.generation.images.http_multipart_json", return_value={
                "data": [{"b64_json": {"invalid": "value"}}],
            }), patch("app.generation.images.image_request_slot"):
                result = generate_product_main_image(CONFIG, "prompt", root / "main.jpg", source)
            self.assertFalse(result["ok"])
            self.assertEqual(result["error_code"], "IMAGE_RESPONSE_INVALID")

    def test_delivery_rejects_credentials_private_hosts_and_redirects_to_them(self):
        public = [(2, 1, 6, "", ("93.184.216.34", 443))]
        private = [(2, 1, 6, "", ("127.0.0.1", 443))]
        with patch("app.generation.image_delivery.socket.getaddrinfo", return_value=public):
            self.assertEqual(_public_image_url("https://cdn.example/image"), "https://cdn.example/image")
            for url in ("file:///etc/passwd", "http://cdn.example/image",
                        "https://user:secret@cdn.example/image", "https://cdn.example:8000/image"):
                with self.subTest(url=url), self.assertRaises(ImageDeliveryError):
                    _public_image_url(url)
        with patch("app.generation.image_delivery.socket.getaddrinfo", return_value=private):
            with self.assertRaises(ImageDeliveryError):
                _public_image_url("https://localhost/image")
            with self.assertRaises(ImageDeliveryError):
                _ImageRedirects().redirect_request(None, None, 302, "", {}, "https://localhost/image")

    def test_delivery_is_bounded_cancelable_and_never_forwards_gateway_auth(self):
        for mode in ("ok", "oversized", "html", "cancelled", "network"):
            with self.subTest(mode=mode):
                response = MagicMock()
                response.__enter__.return_value = response
                response.headers = {"Content-Type": "text/html" if mode == "html" else "image/png"}
                response.read1.side_effect = [b"12345", b""]
                opener = MagicMock()
                opener.open.return_value = response
                if mode == "network":
                    opener.open.side_effect = OSError("https://private-url?secret")
                with patch("app.generation.image_delivery._public_image_url", side_effect=lambda url, **kwargs: url), patch(
                    "app.generation.image_delivery.build_opener", return_value=opener,
                ), patch("app.generation.image_delivery.MAX_IMAGE_DELIVERY_BYTES", 4 if mode == "oversized" else 99):
                    if mode == "ok":
                        self.assertEqual(download_generated_image("https://cdn.invalid/image"),
                                         base64.b64encode(b"12345").decode())
                    else:
                        exception = ImageGenerationCancelled if mode == "cancelled" else ImageDeliveryError
                        with self.assertRaises(exception) as error:
                            download_generated_image("https://cdn.invalid/image", cancel_check=lambda: mode == "cancelled")
                        self.assertNotIn("secret", str(error.exception))
                request = opener.open.call_args.args[0]
                self.assertIsNone(request.get_header("Authorization"))
