"""Import main-image recovery uses confirmed references and never paid test calls."""

import hashlib
import json
from contextlib import nullcontext
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch
from uuid import uuid4

from PIL import Image, ImageDraw

from app.domain.contracts import AssetRole, ProductDraft
from app.generation.rate_limit import ImageGenerationCancelled
from app.importers.main_image import ensure_import_main_image
from app.product_processing import image_asset


def fixture(root, **evidence):
    source = root / "info.jpg"
    Image.new("RGB", (100, 100), "white").save(source)
    asset = image_asset(source, AssetRole.DETAIL)
    asset.origin = "upload"
    draft = ProductDraft(assets=[asset])
    draft.title.value = "Original title"
    draft.skus[0].sku.value = "TEST-ID"
    analysis = {"same_subject": True, "images": [{
        "file": asset.path, "role": "detail", "single_product_subject": True,
        "has_visible_text": True, "white_background": True, "confidence": .95, **evidence,
    }], "requires_review": True, "warnings": []}
    return draft, analysis


def generate(config, prompt, output, reference, **kwargs):
    output.parent.mkdir(parents=True, exist_ok=True)
    image = Image.new("RGB", (480, 480), "white")
    ImageDraw.Draw(image).rectangle((180, 100, 300, 380), fill="blue")
    image.save(output)
    return {"ok": True, "attempts": 1}


class ImportMainImageTests(TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.lock = patch("app.importers.main_image.product_image_generation_lock", return_value=nullcontext())
        self.lock.start()
        self.addCleanup(self.lock.stop)

    def test_existing_verified_main_never_generates(self):
        draft, vision = fixture(self.root, role="main", has_visible_text=False)
        with patch("app.importers.main_image.generate_product_main_image") as request:
            result = ensure_import_main_image(draft, vision, {}, self.root / "prepared")
        request.assert_not_called()
        self.assertEqual(result["main_image"], draft.assets[0].path)
        self.assertEqual(result["main_image_generation"]["status"], "original_reused")
        self.assertEqual(len(draft.assets), 1)

    def test_explicit_filename_main_role_is_preserved_without_generation(self):
        draft, vision = fixture(self.root, role="main", source="filename_rules",
                                has_visible_text=None, single_product_subject=None)
        with patch("app.importers.main_image.generate_product_main_image") as request:
            result = ensure_import_main_image(draft, vision, {}, self.root / "prepared")
        request.assert_not_called()
        self.assertEqual(result["main_image"], draft.assets[0].path)
        self.assertEqual(result["main_image_generation"]["status"], "original_role_preserved")

    def test_information_image_generates_and_preserves_original_fields_and_assets(self):
        draft, vision = fixture(self.root, role="main")
        with patch("app.importers.main_image.generate_product_main_image", side_effect=generate) as request:
            result = ensure_import_main_image(draft, vision, {}, self.root / "prepared")
        request.assert_called_once()
        self.assertEqual(draft.title.value, "Original title")
        self.assertEqual(draft.skus[0].sku.value, "TEST-ID")
        self.assertEqual(draft.assets[0].role, AssetRole.DETAIL)
        self.assertEqual(result["images"][0]["role"], "detail")
        self.assertEqual(draft.assets[1].role, AssetRole.MAIN)
        self.assertEqual(result["main_image"], draft.assets[1].path)
        self.assertTrue(result["requires_review"])
        self.assertIsNone(result["images"][1]["has_visible_text"])
        self.assertEqual(draft.assets[1].sha256, hashlib.sha256(Path(draft.assets[1].path).read_bytes()).hexdigest())

    def test_unknown_multiple_style_and_spec_evidence_never_generates(self):
        for override in (
            {"single_product_subject": False}, {"single_product_subject": None},
            {"confidence": .3}, {"role": "style_reference"}, {"role": "spec_1_image"},
        ):
            with self.subTest(override=override):
                draft, vision = fixture(self.root, **override)
                with patch("app.importers.main_image.generate_product_main_image") as request:
                    result = ensure_import_main_image(draft, vision, {}, self.root / "prepared")
                request.assert_not_called()
                self.assertIsNone(result["main_image"])
        draft, vision = fixture(self.root)
        vision["same_subject"] = False
        with patch("app.importers.main_image.generate_product_main_image") as request:
            ensure_import_main_image(draft, vision, {}, self.root / "prepared")
        request.assert_not_called()

    def test_success_and_failure_cache_survive_fresh_parser_ids(self):
        for success in (False, True):
            with self.subTest(success=success):
                destination = self.root / str(success)
                with patch("app.importers.main_image.generate_product_main_image",
                           side_effect=generate if success else lambda *a, **k: {
                               "ok": False, "attempts": 1, "error_code": "UPSTREAM_FORMAT",
                           }) as request:
                    first, analysis = fixture(self.root)
                    ensure_import_main_image(first, analysis, {}, destination)
                    second, analysis = fixture(self.root)
                    result = ensure_import_main_image(second, analysis, {}, destination)
                request.assert_called_once()
                self.assertTrue(result["main_image_generation"]["reused"])
                self.assertEqual(len(second.assets), 2 if success else 1)
                self.assertEqual(second.title.value, "Original title")
                self.assertEqual(result["main_image_generation"]["status"], "generated" if success else "failed")

    def test_generated_file_is_validated_even_if_provider_reports_success(self):
        draft, vision = fixture(self.root)
        def bad_output(config, prompt, output, reference, **kwargs):
            output.parent.mkdir(parents=True, exist_ok=True)
            Image.new("RGB", (480, 480), "black").save(output)
            return {"ok": True}
        with patch("app.importers.main_image.generate_product_main_image", side_effect=bad_output):
            result = ensure_import_main_image(draft, vision, {}, self.root / "prepared")
        self.assertEqual(result["main_image_generation"]["error_code"], "IMAGE_BACKGROUND_NOT_WHITE")
        self.assertIsNone(result["main_image"])
        self.assertEqual(len(draft.assets), 1)

    def test_damaged_cache_is_not_accepted_as_main(self):
        draft, vision = fixture(self.root)
        destination = self.root / "prepared"
        with patch("app.importers.main_image.generate_product_main_image", side_effect=generate) as request:
            ensure_import_main_image(draft, vision, {}, destination)
            (destination / "import-white-main.jpg").write_bytes(b"damaged")
            draft, vision = fixture(self.root)
            ensure_import_main_image(draft, vision, {}, destination)
        self.assertEqual(request.call_count, 2)

    def test_cancellation_prevents_requests(self):
        draft, vision = fixture(self.root)
        with patch("app.importers.main_image.generate_product_main_image") as request:
            with self.assertRaises(ImageGenerationCancelled):
                ensure_import_main_image(draft, vision, {}, self.root, cancel_check=lambda: True)
        request.assert_not_called()

    def test_worker_saves_fallback_main_in_both_import_modes_for_all_three_templates(self):
        from app.worker import actors

        for template in ("amazon-us-v1", "miaoshou-crossborder-v1", "douyin-miaoshou-v1"):
            for unified in (False, True):
                with self.subTest(template=template, unified=unified):
                    root = self.root / template / str(unified)
                    root.mkdir(parents=True)
                    draft, vision = fixture(root)
                    record = SimpleNamespace(
                        id=uuid4(), batch_id=uuid4(), status="pending", storage_path=str(root),
                        original_name="product", created_at=datetime.now(timezone.utc), summary={},
                    )
                    database = Mock()
                    database.__enter__ = Mock(return_value=database)
                    database.__exit__ = Mock(return_value=None)
                    database.bind = None
                    database.get.side_effect = [record, SimpleNamespace(template_key=template)]
                    database.scalar.return_value = record
                    database.scalars.return_value.all.return_value = []
                    with patch.object(actors, "SessionLocal", return_value=database), patch.object(
                        actors, "import_content_sha256", return_value="a" * 64,
                    ), patch.object(actors, "load_dotenv", return_value={
                        "PRODUCT_PREPARATION_ENABLED": "true" if unified else "false",
                    }), patch.object(actors, "import_loose_files", return_value=draft), patch.object(
                        actors, "analyze_product_images", return_value=vision,
                    ), patch("app.product_preparation.prepare_import_product", return_value=(draft, vision, {})), patch.object(
                        actors, "adapt_listing_for_template", side_effect=lambda d, *a, **k: (d, {}),
                    ), patch.object(actors, "_save_product", return_value=SimpleNamespace(id=draft.id)) as save, patch(
                        "app.importers.main_image.generate_product_main_image", side_effect=generate,
                    ) as request:
                        actors.parse_import.fn(str(record.id))
                    self.assertEqual(record.status, "completed", getattr(record, "error_message", None))
                    request.assert_called_once()
                    saved = save.call_args.args[2]
                    self.assertEqual(saved.assets[0].role, AssetRole.DETAIL)
                    self.assertEqual(saved.assets[1].role, AssetRole.MAIN)
                    self.assertEqual(saved.skus[0].sku.value, "TEST-ID")
                    self.assertEqual(record.summary["vision"]["main_image_generation"]["status"], "generated")
                    self.assertIn("已补生成白底主图", record.error_message)
