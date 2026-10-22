"""Product preparation rules and durable stage reuse, with no paid API calls."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from unittest.mock import Mock
from types import SimpleNamespace
from uuid import uuid4

from fastapi import HTTPException, UploadFile
from io import BytesIO
from PIL import Image
from pydantic import ValidationError

from app.domain.contracts import FieldSource, ProductDraft, SourceField
from app.http_client import HttpRequestError
from app.product_processing import ProductExtraction, build_draft, extract_product, prepare_product, size_price
from app.product_processing import image_asset
from app.domain.contracts import AssetRole, StepStatus
from app.pipeline.context import context_from_product
from app.pipeline.stages import generate_images
from app.api import routes


def extraction():
    return {
        "product_name": "小狗护食员", "dimensions_mm": [75, 62, 65],
        "dimension_evidence": "约75×62×65mm", "dominant_color": "焦糖棕",
        "component_colors": ["奶油白", "焦糖棕", "饼干黄", "炭黑"],
        "design_inspiration": "小狗守护饼干", "function": "按下骨头前爪转动，松手复位；待打样验证",
        "same_product": True, "subject": {
            "image_index": 0, "bbox": [.4, .05, .95, .45],
            "description": "含底座、饼干和骨头的完整小狗摆件，保留层纹",
        },
    }


class ProductProcessingTests(TestCase):
    def test_processing_route_rejects_other_templates_and_import_spoofing(self):
        with patch.object(routes, "_owned_batch", return_value=SimpleNamespace(template_key="amazon-us-v1")):
            with self.assertRaises(HTTPException) as caught:
                routes.upload_product_processing(uuid4(), Mock(), "test", [], "single_product")
            self.assertEqual(caught.exception.status_code, 422)
        with self.assertRaises(HTTPException):
            routes.upload_import(uuid4(), Mock(), "test", [], "product_processing")

    def test_upload_modes_create_separate_tasks_and_reserve_capacity(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            settings = SimpleNamespace(
                storage_root=root, max_product_images=50, max_batch_products=20,
                max_upload_bytes=1000000, max_image_pixels=100000,
            )
            batch = SimpleNamespace(status="draft")

            def uploads():
                result = []
                for color in ("red", "blue"):
                    buffer = BytesIO()
                    Image.new("RGB", (50, 50), color).save(buffer, format="PNG")
                    buffer.seek(0)
                    result.append(UploadFile(buffer, filename=f"{color}.png"))
                return result

            for mode, count in (("single_product", 1), ("per_image", 2)):
                db = Mock()
                db.scalar.side_effect = [0, 0]
                db.scalars.return_value.all.return_value = []
                with patch.object(routes, "_owned_batch", return_value=batch), patch.object(
                    routes, "get_settings", return_value=settings,
                ), patch.object(routes.parse_import, "send") as send:
                    response = routes._enqueue_uploads(uuid4(), db, "test", uploads(), "product_processing", mode)
                self.assertEqual(len(response["import_ids"]), count)
                self.assertEqual(send.call_count, count)
                records = [call.args[0] for call in db.add.call_args_list]
                self.assertTrue(all(record.kind == "product_processing" for record in records))
                self.assertEqual([len(record.summary["filenames"]) for record in records], [2] if count == 1 else [1, 1])
            db = Mock()
            db.scalar.side_effect = [18, 1]
            with patch.object(routes, "_owned_batch", return_value=batch), patch.object(
                routes, "get_settings", return_value=settings,
            ):
                with self.assertRaises(HTTPException):
                    routes._enqueue_uploads(uuid4(), db, "test", uploads(), "product_processing", "per_image")
            db.add.assert_not_called()

    def test_six_image_plain_slot_reuses_prepared_main_without_model(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            main = root / "main.jpg"
            Image.new("RGB", (480, 480), "white").save(main)
            product = build_draft(ProductExtraction.model_validate(extraction()))
            product.assets = [image_asset(main, AssetRole.MAIN)]
            context = context_from_product(
                product, root / "pipeline", template_key="douyin-miaoshou-v1",
                image_text_language="zh-CN", requested_image_slot="00_product_main_plain",
            )
            with patch("app.config.load_dotenv", return_value={}), patch(
                "app.generation.images.generate_local_product_main_image",
            ) as generate, patch("app.vision.reference_service.ensure_generation_references") as references:
                result = generate_images(context)
            self.assertEqual(result.status, StepStatus.SUCCEEDED)
            self.assertTrue(result.data["images"][0]["reused_product_processing"])
            self.assertEqual(result.data["images"][0]["output"], str(main.resolve()))
            generate.assert_not_called()
            references.assert_not_called()

    def test_price_boundaries_and_missing_axes(self):
        for sides, expected in (
            ((75, 62, 65), 12.99), ((100, 50, 50), 15.99),
            ((150, 50, 50), 15.99), ((150.1, 50, 50), None),
            ((75, None, 65), None),
        ):
            with self.subTest(sides=sides):
                self.assertEqual(size_price(sides), expected)

    def test_prefix_single_color_and_fixed_inventory(self):
        for name in ("小狗护食员", "小狗护食员3D打印", "3d 打印小狗护食员"):
            facts = ProductExtraction.model_validate({**extraction(), "product_name": name})
            draft = build_draft(facts)
            self.assertEqual(draft.title.value, "3D打印小狗护食员")
            self.assertEqual(draft.product_length.value, 75)
            self.assertEqual(len(draft.skus), 1)
            self.assertEqual(draft.skus[0].sku_spec_name.value, "焦糖棕")
            self.assertEqual(draft.skus[0].spec_1.value, "焦糖棕")
            self.assertEqual(draft.skus[0].stock.value, 100)
            self.assertIn("待打样验证", draft.form_data["attributes"])

    def test_existing_manual_fields_and_ids_survive(self):
        draft = ProductDraft()
        draft.title = SourceField(value="人工标题", source=FieldSource.MANUAL)
        draft.spu.value = "existing-spu"
        draft.skus[0].sku.value = "existing-sku"
        draft.skus[0].stock.value = 17
        draft.form_data["attributes"] = "人工属性"
        result = build_draft(ProductExtraction.model_validate(extraction()), draft)
        self.assertEqual(result.title.value, "人工标题")
        self.assertEqual(result.spu.value, "existing-spu")
        self.assertEqual(result.skus[0].sku.value, "existing-sku")
        self.assertEqual(result.skus[0].stock.value, 17)
        self.assertEqual(result.form_data["attributes"], "人工属性")

    def test_reject_invalid_geometry_and_dimensions(self):
        for bounds in ([.9, .1, .4, .5], [0, 0, 2, 1], [0, 0, float("nan"), 1]):
            with self.assertRaises(ValidationError):
                ProductExtraction.model_validate({**extraction(), "subject": {
                    **extraction()["subject"], "bbox": bounds,
                }})
        with self.assertRaises(ValidationError):
            ProductExtraction.model_validate({**extraction(), "dimensions_mm": [-1, 62, 65]})

    def test_model_fallback_and_reject_different_subjects(self):
        with TemporaryDirectory() as directory:
            image = Path(directory) / "reference.jpg"
            Image.new("RGB", (100, 100), "white").save(image)
            config = {"AIHUB_IMAGE_BASE_URL": "https://test.invalid/v1", "AIHUB_IMAGE_API_KEY": "test"}
            with patch("app.product_processing.vision_request_slot"), patch(
                "app.product_processing.http_json",
                side_effect=[HttpRequestError("not found", status_code=404), {"output_text": json.dumps(extraction())}],
            ) as request:
                result = extract_product([image], config)
                self.assertEqual(result["model"], "gpt-5.6-sol")
                self.assertEqual(request.call_args_list[0].kwargs["payload"]["model"], "gpt-5.6-terra")
            with patch("app.product_processing.vision_request_slot"), patch(
                "app.product_processing.http_json", return_value={"output_text": json.dumps({**extraction(), "same_product": False})},
            ) as request:
                with self.assertRaisesRegex(ValueError, "MULTIPLE_PRODUCTS"):
                    extract_product([image], config)
                self.assertEqual(request.call_count, 1)

    def test_image_failure_retry_keeps_extraction_and_ids(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            image = root / "reference.jpg"
            Image.new("RGB", (1000, 1000), "white").save(image)
            folder = root / "prepared"
            with patch("app.product_processing.extract_product", return_value={"facts": extraction(), "model": "test"}) as extract:
                with patch("app.product_processing.generate_product_main_image", return_value={"ok": False}):
                    with self.assertRaisesRegex(ValueError, "PRODUCT_MAIN_FAILED"):
                        prepare_product([image], folder, {})
                saved = json.loads((folder / "draft.json").read_text(encoding="utf-8"))

                def generate(config, prompt, output, reference, **kwargs):
                    with Image.open(reference) as cropped:
                        self.assertLess(cropped.width, 1000)
                    self.assertIn("3D-print layer lines", prompt)
                    Image.new("RGB", (480, 480), "white").save(output)
                    return {"ok": True, "output": str(output)}

                with patch("app.product_processing.generate_product_main_image", side_effect=generate) as generate_call:
                    result = prepare_product([image], folder, {})
                    again = prepare_product([image], folder, {})
                self.assertEqual(extract.call_count, 1)
                self.assertEqual(generate_call.call_count, 1)
                self.assertEqual(str(result.id), saved["id"])
                self.assertEqual(result.spu.value, saved["spu"]["value"])
                self.assertEqual(result.skus[0].sku.value, saved["skus"][0]["sku"]["value"])
                self.assertEqual(again.assets, result.assets)
                self.assertEqual([a.role.value for a in result.assets], ["main", "detail"])
