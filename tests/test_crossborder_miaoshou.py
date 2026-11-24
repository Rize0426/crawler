import base64
import json
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from fastapi.testclient import TestClient
from openpyxl import load_workbook
from PIL import Image, ImageDraw

from app.api.main import app
from app.api.validation import validate_product
from app.domain.contracts import AssetRole, FieldSource, ProductDraft, StepStatus
from app.domain.pricing import calculate_product_pricing
from app.export.batch_excel import VerifiedAssetUrls, crossborder_product_rows, export_batch
from app.export.crossborder import KEY, adapt_crossborder_copy, copy_fields, copy_problems, publication_issues
from app.export.templates import get_platform_template
from app.generation.crossborder import MAX_BYTES, OUTPUT_SIZE, REQUEST_SIZE, detail_canvas_contract, image_problem
from app.generation.images import generate_detail_image, generate_local_product_main_image
from app.generation.profiles import image_profile
from app.pipeline.context import context_from_product
from app.pipeline.stages import export_product, generate_images, upload_assets
from app.product_processing import image_asset
from app.worker.actors import _stages_for_template, _verified_asset_urls


def product():
    return ProductDraft(
        spu={"value": "SPU-001"}, title={"value": "3D Printed Camera Figure"},
        main_image_title={"value": "Camera Figure"},
        main_image_subtitle={"value": "Moving Lens Cover"},
        product_length={"value": 74}, product_width={"value": 65}, product_height={"value": 75},
        component_colors=["Blue", "Yellow"],
        listing={"description": {"value": "Press the button to lift the lens cover."}},
        form_data={"publication_template": KEY, "attributes": ""},
        skus=[{"sku": {"value": "SKU-001"}, "spec_1": {"value": "Blue"}, "stock": {"value": 100}}],
    )


def assets(root=None):
    paths = {}
    if root is not None:
        for spec in image_profile(KEY, "en").slots:
            path = Path(root) / f"{spec.slot}.jpg"
            Image.new("RGB", OUTPUT_SIZE, "white").save(path)
            paths[spec.slot] = str(path)
    return VerifiedAssetUrls(
        generated_by_slot={spec.slot: f"https://example.test/{spec.slot}.jpg" for spec in image_profile(KEY, "en").slots},
        generated_paths_by_slot=paths,
        verified=True,
    )


class CrossborderTests(TestCase):
    def test_detail_canvas_preserves_natural_caption_policy(self):
        for slot in ("02_detail_closeup", "03_features_function"):
            contract = detail_canvas_contract(slot)
            self.assertIn("moderate subjective comfort or appearance wording", contract)
            self.assertIn("exact source quotations are not required", contract)
            self.assertIn("Do not invent actions, physical capabilities", contract)
            self.assertNotIn("English and factual", contract)
        self.assertIn("English and factual", detail_canvas_contract("04_dimensions_specs"))

    def test_measurement_annotations_are_exclusive_to_the_dimensions_slot(self):
        for slot in ("01_lifestyle_atmosphere", "02_detail_closeup", "03_features_function"):
            with self.subTest(slot=slot):
                contract = detail_canvas_contract(slot)
                self.assertIn("Do not add product measurements, size labels, dimension arrows", contract)
                self.assertNotIn("Dimension annotations belong in this slot", contract)
        self.assertIn("use supplied measurements and units, never estimates",
                      detail_canvas_contract("04_dimensions_specs"))
        with self.assertRaises(ValueError):
            detail_canvas_contract("00_product_main_text")

    def test_domestic_usd_and_cny_calculation_and_fx_change(self):
        self.assertEqual(calculate_product_pricing((74, 65, 75)).final_price, "12.99")
        usd = calculate_product_pricing((74, 65, 75), {"mode": "overseas", "currency": "USD"})
        self.assertEqual((usd.final_price, usd.usd_price, usd.target_margin), ("8.99", "8.99", "96.56"))
        cny = calculate_product_pricing((74, 65, 75), {"mode": "overseas", "currency": "CNY"})
        self.assertEqual((cny.final_price, cny.usd_price, cny.rounded_price), ("59.99", "8.99", "59.91"))
        self.assertNotEqual(
            calculate_product_pricing((74, 65, 75), {"mode": "overseas", "currency": "USD", "exchange_rate": 7.5}).final_price,
            usd.final_price,
        )
        for settings in ({"exchange_rate": 0}, {"target_margin": 1}, {"discount": 0}, {"discount": 2}):
            with self.subTest(settings=settings), self.assertRaises(ValueError):
                calculate_product_pricing((74, 65, 75), settings)

    def test_crossborder_snapshot_reprices_all_skus_without_processing_marker(self):
        draft = product()
        self.assertEqual(draft.skus[0].price.value, 59.99)
        self.assertEqual(draft.form_data["pricing"]["currency"], "CNY")
        draft.form_data["pricing_settings"] = {"currency": "USD"}
        draft.refresh_processing_price()
        self.assertEqual(draft.skus[0].price.value, 8.99)
        restored = ProductDraft.model_validate(draft.model_dump(mode="json"))
        self.assertEqual(restored.form_data["pricing"]["currency"], "USD")
        self.assertEqual(restored.skus[0].price.value, 8.99)
        draft.product_height.value = None
        draft.refresh_processing_price()
        self.assertIsNone(draft.skus[0].price.value)

    def test_risk_checker_and_english_copy(self):
        for text in ("Best seller", "100% safe", "Non-toxic", "FDA approved", "Treat anxiety",
                     "eco-friendly", "free shipping", "Buy now", "Stress-relieving", "迪士尼玩具",
                     "best\u200bseller", "BPA_free", "food–safe"):
            with self.subTest(text=text):
                self.assertTrue(copy_problems(text))
        self.assertFalse(copy_problems("3D printed PLA figure. Press the button to lift the cover."))
        draft = product()
        draft.listing.description.value = "Guaranteed anxiety relief"
        self.assertFalse(publication_issues(draft))
        draft.form_data["attributes"] = "Guaranteed anxiety relief"
        self.assertTrue(any(issue.field == "attributes" for issue in publication_issues(draft)))

    def test_attributes_supply_export_and_generation_description_and_preserve_clearing(self):
        draft = product()
        draft.listing.description.value = "Guaranteed anxiety relief"
        draft.form_data["attributes"] = "Press the button to lift the lens cover."
        with TemporaryDirectory() as root:
            verified = assets(root)
            for attributes in ("Press the button to lift the lens cover.", ""):
                with self.subTest(attributes=attributes):
                    draft.form_data["attributes"] = attributes
                    rows, issues = crossborder_product_rows(draft, verified, first_excel_row=10)
                    self.assertFalse(issues)
                    self.assertEqual(rows[0]["description"], attributes)
                    context = context_from_product(draft, Path(root) / "pipeline", template_key=KEY,
                                                   image_text_language="en")
                    facts = json.loads(context.product_facts_path.read_text(encoding="utf-8"))
                    self.assertEqual(facts["product_info"], attributes)
                    self.assertNotIn("Guaranteed", facts["generation_product_copy"])
                    self.assertEqual(set(facts["detail_facts"].values()), {attributes})
                    self.assertNotIn("description", copy_fields(draft))
        self.assertEqual(draft.listing.description.value, "Guaranteed anxiety relief")

    def test_legacy_description_moves_to_attributes_during_translation(self):
        draft = product()
        del draft.form_data["attributes"]
        draft.listing.description.value = "按下按钮抬起镜头盖。"
        translated_attributes = "Press the button to lift the lens cover."
        response = {key: value for key, value in copy_fields(draft).items() if value}
        response["attributes"] = translated_attributes
        config = {"AIHUB_BASE_URL": "https://example.test", "AIHUB_API_KEY": "test", "AIHUB_TEXT_MODEL": "test"}
        with patch("app.export.crossborder.http_json", return_value={"output_text": json.dumps(response)}):
            translated, audit = adapt_crossborder_copy(draft, config)
        self.assertTrue(audit["ok"])
        self.assertEqual(translated.form_data["attributes"], translated_attributes)
        self.assertEqual(translated.listing.description.value, "按下按钮抬起镜头盖。")
        self.assertFalse(publication_issues(translated))

    def test_crossborder_default_weight_preserves_manual_and_other_templates(self):
        draft = product()
        self.assertEqual((draft.weight.value, draft.weight.source), (1.0, FieldSource.DEFAULT))
        snapshot = draft.model_dump(mode="json")
        for weight, source, expected in ((None, "default", 1.0), (2.5, "manual", 2.5),
                                         (None, "manual", None), (0.8, "llm", 0.8)):
            with self.subTest(weight=weight, source=source):
                snapshot["weight"] = {"value": weight, "source": source}
                restored = ProductDraft.model_validate(snapshot)
                self.assertEqual(restored.weight.value, expected)
        snapshot["form_data"]["publication_template"] = "douyin-miaoshou-v1"
        snapshot["weight"] = {"value": None, "source": "default"}
        self.assertIsNone(ProductDraft.model_validate(snapshot).weight.value)

    def test_translation_is_atomic_preserves_blanks_and_reuses_approved_copy(self):
        draft = product()
        draft.title.value = "摄影师按压摆件"
        source = copy_fields(draft)
        source["title"] = "Camera Figure"
        response = {key: value for key, value in source.items() if value}
        config = {"AIHUB_BASE_URL": "https://example.test", "AIHUB_API_KEY": "test", "AIHUB_TEXT_MODEL": "test"}
        with patch("app.export.crossborder.http_json", return_value={"output_text": json.dumps(response)}) as request:
            translated, audit = adapt_crossborder_copy(draft, config)
            self.assertTrue(audit["ok"])
            self.assertEqual(translated.title.value, "Camera Figure")
            self.assertEqual(translated.form_data["attributes"], "")
            self.assertIsNone(translated.skus[0].spec_2.value)
            self.assertEqual(translated.form_data["_crossborder_source_copy"]["title"], "摄影师按压摆件")
            self.assertEqual(translated.form_data["pricing_settings"]["currency"], "CNY")
            self.assertEqual(translated.skus[0].price.value, 59.99)
            translated.form_data["pricing_settings"]["currency"] = "USD"
            _, reused = adapt_crossborder_copy(translated, config)
            self.assertTrue(reused["reused"])
            self.assertEqual(translated.form_data["pricing_settings"]["currency"], "USD")
            self.assertEqual(translated.skus[0].price.value, 8.99)
            self.assertEqual(request.call_count, 1)
        draft = product()
        draft.title.value = "中文标题"
        with patch("app.export.crossborder.http_json", return_value={"output_text": '{"title":"Best seller"}'}):
            _, audit = adapt_crossborder_copy(draft, config)
            self.assertFalse(audit["ok"])
            self.assertEqual(draft.title.value, "中文标题")
            self.assertTrue(any(issue.code == "CROSSBORDER_TRANSLATION_FAILED" for issue in publication_issues(draft)))

    def test_export_has_22_columns_all_six_images_and_no_optional_defaults(self):
        draft = product()
        draft.form_data["attributes"] = "Press the button to lift the lens cover."
        template = get_platform_template(KEY)
        with TemporaryDirectory() as root:
            verified = assets(root)
            report = export_batch("test", [draft], {str(draft.id): verified}, Path(root),
                                  template.template_path, template.mapping_path, template_key=KEY)
            self.assertEqual(report["import_ready_row_count"], 1)
            wb = load_workbook(report["artifacts"]["ready"])
            try:
                sheet = wb.active
                self.assertEqual(sheet.max_column, 22)
                self.assertEqual(sheet["R10"].value, 59.99)
                self.assertEqual(sheet["C10"].value, "CNY")
                self.assertEqual(sheet["D10"].value, sheet["I10"].value)
                self.assertEqual(len(sheet["D10"].value.split(",")), 6)
                self.assertEqual(sheet["H10"].value, draft.form_data["attributes"])
                self.assertEqual(sheet["U10"].value, 1)
                self.assertEqual(sheet["V10"].value, "7.4X6.5X7.5")
                for column in ("E", "F", "G", "J", "K", "L", "M", "N", "P", "S"):
                    self.assertIsNone(sheet[f"{column}10"].value)
            finally:
                wb.close()
            draft.title.value = "Guaranteed best seller"
            blocked = export_batch("test", [draft], {str(draft.id): verified}, Path(root),
                                   template.template_path, template.mapping_path, template_key=KEY)
            self.assertEqual(blocked["import_ready_row_count"], 0)
            self.assertTrue(any(item["field"] == "title" for item in blocked["issues"]))

    def test_all_six_images_are_square_1024_below_2mb_and_pipeline_exports_crossborder(self):
        draft = product()
        with TemporaryDirectory() as root:
            root = Path(root)
            source = root / "source.jpg"
            image = Image.new("RGB", (600, 600), "white")
            ImageDraw.Draw(image).rectangle((150, 100, 450, 500), fill="blue")
            image.save(source)
            profile = image_profile(KEY, "en")
            self.assertEqual(len(profile.slots), 6)
            self.assertEqual({spec.output_size for spec in profile.slots}, {OUTPUT_SIZE})
            encoded = BytesIO()
            # A large portrait response exercises square normalization and JPEG compression.
            Image.effect_noise((1800, 2400), 100).convert("RGB").save(encoded, format="PNG")
            config = {"AIHUB_IMAGE_BASE_URL": "https://example.test", "AIHUB_IMAGE_API_KEY": "test",
                      "AIHUB_TEXT_MODEL": "test", "AIHUB_IMAGE_MODEL": "test"}
            paths = {}
            for spec in profile.slots[:2]:
                result = generate_local_product_main_image(
                    root / f"{spec.slot}.jpg", source, slot=spec.slot,
                    output_size=OUTPUT_SIZE, max_output_bytes=MAX_BYTES,
                    template_fields={
                        "language": "en", "main_image_title": "Camera Figure",
                        "main_image_subtitle": "Moving Cover", "material": "PLA",
                        "component_colors": ["Blue"], "dimensions_mm": [74, 65, 75],
                    } if spec.slot.endswith("text") else None,
                )
                self.assertTrue(result["ok"])
                with Image.open(result["output"]) as output:
                    self.assertEqual(output.size, OUTPUT_SIZE)
                self.assertEqual((result["width"], result["height"]), OUTPUT_SIZE)
                self.assertLessEqual(Path(result["output"]).stat().st_size, MAX_BYTES)
                paths[spec.slot] = result["output"]
            with patch("app.generation.images.http_multipart_json", return_value={
                "data": [{"b64_json": base64.b64encode(encoded.getvalue()).decode()}],
            }) as request:
                for spec in profile.slots[2:]:
                    result = generate_detail_image(
                        config, "Square English product image", root / f"{spec.slot}.jpg", [source],
                        output_size=OUTPUT_SIZE, request_size=REQUEST_SIZE, max_output_bytes=MAX_BYTES,
                    )
                    self.assertTrue(result["ok"], result)
                    self.assertEqual((result["width"], result["height"]), OUTPUT_SIZE)
                    self.assertLessEqual(result["file_size_bytes"], MAX_BYTES)
                    self.assertEqual(request.call_args.kwargs["fields"]["size"], REQUEST_SIZE)
                    self.assertFalse(image_problem(result["output"]))
                    paths[spec.slot] = result["output"]
            context = context_from_product(draft, root / "pipeline", template_key=KEY, image_text_language="en")
            facts = json.loads(context.product_facts_path.read_text(encoding="utf-8"))
            self.assertEqual(facts["main_image_template"]["language"], "en")
            self.assertNotRegex(facts["generation_product_copy"], r"[\u3400-\u9fff]")
            (context.output_dir / "oss_assets.json").write_text(json.dumps({
                "public_access_complete": True,
                "details": [{"slot": slot, "public_url": url, "local_path": paths[slot],
                             "ok": True, "public_reachable": True}
                            for slot, url in assets().generated_by_slot.items()],
            }), encoding="utf-8")
            result = export_product(context)
            self.assertTrue(Path(result.data["path"]).is_file())
            self.assertEqual(result.data["audit"]["import_ready_row_count"], 1)
            Image.new("RGB", (800, 800), "white").save(paths[profile.slots[0].slot])
            result = export_product(context)
            self.assertFalse(result.reused)
            self.assertEqual(result.data["audit"]["import_ready_row_count"], 0)

    def test_invalid_images_block_export_and_upload_before_network_calls(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            verified = assets(root)
            draft = product()
            for size in ((800, 800), (1024, 900), (480, 480)):
                Image.new("RGB", size, "white").save(verified.generated_paths_by_slot["02_detail_closeup"])
                _, issues = crossborder_product_rows(draft, verified, first_excel_row=10)
                self.assertTrue(any(issue.code == "CROSSBORDER_IMAGE_INVALID" for issue in issues))
            oversized = Path(verified.generated_paths_by_slot["02_detail_closeup"])
            Image.new("RGB", OUTPUT_SIZE, "white").save(oversized)
            with oversized.open("ab") as handle:
                handle.write(b" " * MAX_BYTES)
            self.assertIn("2 MB", image_problem(oversized))
            oversized.write_bytes(b"not an image")
            self.assertTrue(image_problem(oversized))
            oversized.unlink()
            self.assertTrue(image_problem(oversized))
            context = context_from_product(draft, root / "pipeline", template_key=KEY, image_text_language="en")
            (context.output_dir / "image_results.json").write_text(json.dumps([
                {"slot": slot, "ok": True, "output": path}
                for slot, path in verified.generated_paths_by_slot.items()
            ]), encoding="utf-8")
            with patch("app.assets.oss.upload_pipeline_assets") as upload:
                result = upload_assets(context)
                self.assertEqual(result.status, StepStatus.FAILED)
                upload.assert_not_called()
            self.assertFalse(image_problem(verified.generated_paths_by_slot["00_product_main_plain"]))

    def test_worker_preserves_selected_generated_image_paths_for_export_checks(self):
        records = [
            SimpleNamespace(
                id=str(index), public_verified=True, public_url=f"https://example.test/{index}.jpg",
                role="detail", origin="generated", sku_id=None, position=index,
                slot="02_detail_closeup", storage_path=f"/images/02_detail_closeup.retry-{index}.jpg",
            )
            for index in range(2)
        ]
        verified = _verified_asset_urls(records)
        self.assertEqual(verified.generated_by_slot["02_detail_closeup"], records[1].public_url)
        self.assertEqual(verified.generated_paths_by_slot["02_detail_closeup"], records[1].storage_path)

    def test_pipeline_and_worker_exports_keep_the_selected_sku_image(self):
        draft = product()
        sku = draft.skus[0]
        sku.upload_sku_image = True
        sku_url = "https://example.test/sku-selected.jpg"
        with TemporaryDirectory() as directory:
            root = Path(directory)
            generated = assets(root)
            sku_path = root / "sku-selected.jpg"
            Image.new("RGB", OUTPUT_SIZE, "blue").save(sku_path)
            sku_asset = image_asset(sku_path, AssetRole.SKU)
            sku_asset.sku_id = sku.id
            draft.assets = [sku_asset]
            context = context_from_product(draft, root / "pipeline", template_key=KEY, image_text_language="en")
            (context.output_dir / "oss_assets.json").write_text(json.dumps({
                "public_access_complete": True,
                "all_input_assets": [
                    {"ok": True, "role": "sku", "sku_id": str(sku.id),
                     "public_reachable": True, "public_url": sku_url},
                ],
                "details": [
                    {"slot": slot, "public_url": url, "local_path": generated.generated_paths_by_slot[slot],
                     "ok": True, "public_reachable": True}
                    for slot, url in generated.generated_by_slot.items()
                ],
            }), encoding="utf-8")
            result = export_product(context)
            self.assertEqual(result.data["audit"]["import_ready_row_count"], 1)
            wb = load_workbook(result.data["audit"]["artifacts"]["ready"])
            try:
                self.assertEqual(wb["模板"]["S10"].value, sku_url)
            finally:
                wb.close()
            records = [
                SimpleNamespace(
                    id=slot, public_verified=True, public_url=url, role="detail", origin="generated",
                    sku_id=None, position=index, slot=slot, storage_path=generated.generated_paths_by_slot[slot],
                )
                for index, (slot, url) in enumerate(generated.generated_by_slot.items())
            ]
            records.extend([
                SimpleNamespace(id="sku", public_verified=True, public_url=sku_url,
                                role="sku", origin="upload", sku_id=sku.id, position=6,
                                slot=None, storage_path=str(sku_path)),
                SimpleNamespace(id="failed", public_verified=False, public_url="https://example.test/unverified.jpg",
                                role="sku", origin="upload", sku_id=sku.id, position=7,
                                slot=None, storage_path=str(sku_path)),
            ])
            verified = _verified_asset_urls(records)
            self.assertEqual(verified.sku_by_id, {str(sku.id): sku_url})
            rows, issues = crossborder_product_rows(draft, verified, first_excel_row=10)
            self.assertFalse(issues)
            self.assertEqual(rows[0]["sku_image"], sku_url)
            self.assertNotIn(sku_url, rows[0]["main_images"])
            self.assertNotIn(sku_url, rows[0]["detail_images"])

    def test_pipeline_and_single_slot_retries_keep_square_contract(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            source, reference = root / "source.jpg", root / "reference.jpg"
            Image.new("RGB", OUTPUT_SIZE, "white").save(source)
            Image.new("RGB", (600, 900), "green").save(reference)
            draft = product()
            draft.form_data["attributes"] = "Function: Press the button to lift the lens cover."
            draft.listing.bullet_points[0].value = "Approximate model dimensions: 74 x 65 x 75 mm."
            draft.assets = [image_asset(source, AssetRole.MAIN)]
            context = context_from_product(draft, root / "pipeline", template_key=KEY, image_text_language="en")
            facts = json.loads(context.product_facts_path.read_text(encoding="utf-8"))
            self.assertIn("74 x 65 x 75 mm", facts["generation_product_copy"])
            self.assertNotIn("74 x 65 x 75 mm", facts["detail_product_copy"])
            self.assertNotIn("Press the button", facts["detail_product_copy"])
            # Historical confirmed snapshots did not have the isolated detail copy.
            del facts["detail_product_copy"]
            context.product_facts_path.write_text(json.dumps(facts), encoding="utf-8")
            context = context_from_product(draft, root / "pipeline", template_key=KEY, image_text_language="en")
            facts = json.loads(context.product_facts_path.read_text(encoding="utf-8"))
            self.assertNotIn("74 x 65 x 75 mm", facts["detail_product_copy"])

            def select_references(**kwargs):
                (kwargs["destination"] / "reference_selection.json").write_text(json.dumps({
                    "selected_sources": [{"candidate_id": "ref", "url": "https://example.test/ref", "file": str(reference)}],
                }), encoding="utf-8")
                return [reference]

            def detail(_config, prompt, output, _images, **options):
                self.assertEqual(options["output_size"], OUTPUT_SIZE)
                self.assertEqual(options["request_size"], REQUEST_SIZE)
                self.assertEqual(options["max_output_bytes"], MAX_BYTES)
                self.assertIn("1:1", prompt)
                self.assertNotIn("16:9", prompt)
                if output.name.startswith(("02_detail_closeup", "03_features_function")):
                    self.assertNotIn("Approximate model dimensions", prompt)
                    self.assertNotIn("74 x 65 x 75 mm", prompt)
                    self.assertIn("Do not add product measurements, size labels, dimension arrows", prompt)
                elif output.name.startswith("04_dimensions_specs"):
                    self.assertIn("Length: 74", prompt)
                    self.assertIn("Dimension annotations belong in this slot only", prompt)
                if not output.name.startswith("01_lifestyle_atmosphere"):
                    self.assertTrue(options["scene_reference_path"].is_file())
                    self.assertIn("套图主环境参考", prompt)
                    if output.name.startswith(("03_features_function", "04_dimensions_specs")):
                        self.assertEqual(options["external_reference_paths"], [])
                else:
                    self.assertIsNone(options["scene_reference_path"])
                output.parent.mkdir(parents=True, exist_ok=True)
                Image.new("RGB", OUTPUT_SIZE, "white").save(output)
                return {"ok": True, "output": str(output)}

            with patch("app.config.load_dotenv", return_value={}), patch(
                "app.vision.reference_service.ensure_generation_references", side_effect=select_references,
            ), patch("app.generation.detail_content.prepare_detail_content_plan", return_value={}), patch(
                "app.generation.images.generate_detail_image", side_effect=detail,
            ) as generate:
                result = generate_images(context)
                self.assertEqual(result.status, StepStatus.SUCCEEDED)
                self.assertEqual(result.data["success_count"], 6)
                self.assertEqual(generate.call_count, 4)
                for item in result.data["images"]:
                    self.assertFalse(image_problem(item["output"]))
                self.assertTrue(generate_images(context).reused)
                Image.new("RGB", (800, 800), "white").save(result.data["images"][2]["output"])
                result = generate_images(context)
                self.assertEqual(result.status, StepStatus.SUCCEEDED)
                self.assertFalse(result.reused)
                self.assertEqual(generate.call_count, 5)
                context.requested_image_slot = "03_features_function"
                context.force_image_generation = True
                context.image_task_attempt = 1
                self.assertEqual(generate_images(context).status, StepStatus.SUCCEEDED)
                self.assertEqual(generate.call_count, 6)
                context.requested_image_slot = "00_product_main_plain"
                self.assertEqual(generate_images(context).status, StepStatus.SUCCEEDED)

    def test_api_requires_english_and_previews_overseas(self):
        client = TestClient(app)
        response = client.post("/api/v1/product-pricing", headers={"x-user-id": "test"}, json={
            "dimensions_mm": [74, 65, 75], "settings": {"mode": "overseas", "currency": "USD"},
        })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["final_price"], "8.99")
        response = client.post("/api/v1/batches", headers={"x-user-id": "test"}, json={
            "name": "Crossborder", "template_key": KEY, "image_text_language": "zh-CN",
        })
        self.assertEqual(response.status_code, 422)
        self.assertNotIn("generate_copy", [stage for stage, _ in _stages_for_template(KEY)])
        with self.assertRaises(ValueError):
            image_profile(KEY, "zh-CN")
        draft = product()
        draft.skus[0].spec_3.value = "Large"
        _, issues = crossborder_product_rows(draft, assets(), first_excel_row=10)
        self.assertTrue(any(issue.code == "CROSSBORDER_SPEC_LIMIT" for issue in issues))
