"""Editable template fields, offline typography, cache reuse and source tracing."""

import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from PIL import Image, ImageChops, ImageDraw

from app.domain.contracts import AssetRole, FieldSource, ProductDraft, SourceField, StepName, StepStatus
from app.generation.images import generate_local_product_main_image
from app.generation.main_template import ROOT, _arc, _font, render_template
from app.importers.service import apply_vision_form_data, import_json, import_txt
from app.pipeline.context import clean_main_source, context_from_product
from app.pipeline.stages import generate_images, idempotency_key
from app.product_processing import ProductExtraction, build_draft, image_asset


def fields(**overrides):
    return {
        "main_image_title": "河狸盖个章", "main_image_subtitle": "创意按压摆件",
        "material": "PLA", "component_colors": ["奶茶棕", "奶油白", "番茄红", "深咖", "金"],
        "dimensions_mm": [86, 66, 72], **overrides,
    }


def subject_image():
    image = Image.new("RGB", (360, 360), "white")
    ImageDraw.Draw(image).rounded_rectangle((70, 45, 290, 320), radius=15, fill="#ac733a")
    return image


class MainImageFieldsTests(TestCase):
    def test_processing_uses_raw_name_and_preserves_manual_blanks(self):
        facts = ProductExtraction.model_validate({
            "product_name": "河狸盖个章", "dimensions_mm": [86, 66, 72],
            "toy_type": "按压摆件", "main_image_subtitle": "创意按压摆件",
            "dominant_color": "棕", "component_colors": ["棕", "白"],
            "design_inspiration": "河狸", "function": "按压",
            "same_product": True,
            "subject": {"image_index": 0, "bbox": [0, 0, 1, 1], "description": "完整商品"},
        })
        draft = build_draft(facts)
        self.assertEqual(draft.title.value, "3D打印河狸盖个章")
        self.assertEqual(draft.main_image_title.value, "河狸盖个章")
        self.assertEqual(draft.main_image_subtitle.value, "创意按压摆件")
        self.assertEqual(draft.material.value, "PLA")
        for name in ("main_image_title", "main_image_subtitle", "material", "product_length"):
            setattr(draft, name, SourceField(value=None, source=FieldSource.MANUAL))
        draft.component_colors = []
        draft.component_colors_source = "manual"
        reloaded = ProductDraft.model_validate_json(draft.model_dump_json())
        build_draft(facts, reloaded)
        apply_vision_form_data(reloaded, {
            "product_name": "模型的新名称", "material": "PETG", "component_colors": ["红"],
            "product_dimensions": "9x8x7cm", "main_image_subtitle": "替代副标题",
        })
        for name in ("main_image_title", "main_image_subtitle", "material", "product_length"):
            self.assertIsNone(getattr(reloaded, name).value)
        self.assertEqual(reloaded.component_colors, [])
        self.assertEqual(reloaded.title.value, "3D打印河狸盖个章")

    def test_import_sku_fallback_yields_to_explicit_colors_but_never_manual_clear(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "facts.txt"
            path.write_text(
                "商品名称：河狸盖个章\n主标题：河狸先盖个章\n副标题：桌面创意摆件\n材质：PETG\n"
                "商品尺寸：8.6x6.6x7.2cm\nSKU规格名称：焦糖棕/奶油白\nSKU编码：SKU-1\n",
                encoding="utf-8",
            )
            draft = import_txt(path)
            self.assertEqual(draft.skus[0].sku_spec_name.value, "颜色")
            self.assertEqual(draft.skus[0].spec_1.value, "焦糖棕/奶油白")
            self.assertTrue(draft.skus[0].sku_spec_name.warnings)
            self.assertEqual(draft.main_image_title.value, "河狸先盖个章")
            self.assertEqual(draft.material.value, "PETG")
            self.assertEqual(draft.main_image_subtitle.value, "桌面创意摆件")
            self.assertEqual(draft.component_colors, ["焦糖棕", "奶油白"])
            self.assertEqual(draft.component_colors_source, "sku_spec_name")
            self.assertEqual(draft.product_length.value, 86)
            colors = Path(directory) / "colors.json"
            colors.write_text(json.dumps({"component_colors": ["奶茶棕", "奶油白"]}), encoding="utf-8")
            import_json(colors, draft)
            self.assertEqual(draft.component_colors, ["奶茶棕", "奶油白"])
            self.assertEqual(draft.component_colors_source, "extracted")
            draft.component_colors = []
            draft.component_colors_source = "manual"
            draft.material = SourceField(value="", source=FieldSource.MANUAL)
            import_txt(path, draft)
            import_json(colors, draft)
            self.assertEqual(draft.component_colors, [])
            self.assertEqual(draft.material.value, "")

    def test_legacy_processing_prefix_migration_does_not_touch_explicit_fields(self):
        legacy = {"form_data": {
            "product_name": "3D打印河狸盖个章", "product_processing_profile": "miaoshou-v1",
        }}
        draft = ProductDraft.model_validate(legacy)
        self.assertEqual(draft.main_image_title.value, "河狸盖个章")
        draft.main_image_title = SourceField(value="", source=FieldSource.MANUAL)
        self.assertEqual(ProductDraft.model_validate_json(draft.model_dump_json()).main_image_title.value, "")
        self.assertEqual(ProductDraft.model_validate({
            "form_data": {"product_name": "3D打印机模型"},
        }).main_image_title.value, "3D打印机模型")


class TemplateRendererTests(TestCase):
    def test_latin_subtitle_uses_proportional_spacing_and_a_shared_baseline(self):
        font = _font(60)
        for text in ("3D", "PLA", "3D打印", "PLA材质", "3Dgy"):
            with self.subTest(text=text):
                strip = _arc(text, 60, outlined=False)
                self.assertLessEqual(strip.width, font.getlength(text) + 12)
                box = font.getbbox(text)
                self.assertLessEqual(strip.height, box[3] - box[1] + 12)

    def test_production_curved_titles_fit_and_footer_uses_current_values_offline(self):
        boxes = json.loads((ROOT / "layout.json").read_text(encoding="utf-8"))["boxes"]
        with TemporaryDirectory() as directory, patch(
            "app.generation.images.generate_detail_image", side_effect=AssertionError("No image model allowed"),
        ), patch("app.http_client.http_json", side_effect=AssertionError("No network allowed")):
            source = Path(directory) / "white.jpg"
            subject_image().save(source)
            for title in (
                "河狸盖个章", "河狸先盖个章", "河狸先来盖个章",
                "仓鼠存钱罐", "麒麟机械摆件", "蜜獾齿轮储蓄罐",
            ):
                with self.subTest(title=title):
                    output = Path(directory) / f"{len(title)}.jpg"
                    result = generate_local_product_main_image(
                        output, source, slot="00_product_main_text", product_name="不应上图",
                        template_fields=fields(main_image_title=title),
                    )
                    self.assertTrue(result["ok"], result)
                    self.assertEqual(result["generation_method"], "local_orange_frame")
                    self.assertIsNone(result["image_model"])
                    self.assertEqual(result["attempts"], 0)
                    self.assertEqual(result["source_sha256"], hashlib.sha256(source.read_bytes()).hexdigest())
                    self.assertEqual(result["footer"]["dimensions"]["text"], "约 86×66×72 mm")
                    self.assertEqual(result["colors_displayed"], ["奶茶棕", "奶油白", "番茄红"])
                    self.assertEqual(len(result["colors_input"]), 5)
                    for name in ("title", "subtitle"):
                        left, top, right, bottom = result[f"rendered_{name}"]["rendered_box"]
                        box = boxes[name]
                        self.assertTrue(box[0] <= left < right <= box[2])
                        self.assertTrue(box[1] <= top < bottom <= box[3])
                    with Image.open(output) as actual:
                        self.assertEqual(actual.size, (480, 480))
                        self.assertLess(sum(actual.getpixel((240, 260))), 720)
                    self.assertLess(output.stat().st_size, 3 * 1024 * 1024)

    def test_blank_fields_and_overflow_colors(self):
        image, metadata = render_template(subject_image(), fields(
            main_image_title="", main_image_subtitle="", material="",
            component_colors=[], dimensions_mm=[86, None, 72],
        ))
        self.assertIsNone(metadata["rendered_title"]["rendered_box"])
        self.assertIsNone(metadata["rendered_subtitle"]["rendered_box"])
        self.assertTrue(all(not value["text"] for value in metadata["footer"].values()))
        with Image.open(ROOT / "template-background.png") as source:
            background = source.convert("RGB").resize((480, 480), Image.Resampling.LANCZOS)
        self.assertIsNone(ImageChops.difference(image.crop((50, 10, 440, 125)), background.crop((50, 10, 440, 125))).getbbox())
        _, metadata = render_template(subject_image(), fields(
            main_image_title="", main_image_subtitle="",
            component_colors=["焦糖牛奶棕", "奶油米白色", "深焦糖棕色", "浅奶油黄色"],
            dimensions_mm=[72, 86.5, 66],
        ))
        self.assertEqual(metadata["colors_displayed"], ["焦糖牛奶棕", "奶油米白色"])
        self.assertEqual(metadata["footer"]["colors"]["font_size"], 30)
        self.assertEqual(metadata["footer"]["dimensions"]["text"], "约 72×86.5×66 mm")


class TemplatePipelineTests(TestCase):
    def test_template_retry_uses_published_plain_instead_of_prepared_main_or_unpublished_candidate(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            prepared, corrected, candidate = [root / name for name in ("white-main.jpg", "plain.retry-2.jpg", "plain.retry-3.jpg")]
            Image.new("RGB", (480, 480), "black").save(prepared)
            subject_image().save(corrected)
            Image.new("RGB", (480, 480), "red").save(candidate)
            original = image_asset(prepared, AssetRole.MAIN)
            draft = ProductDraft(assets=[original])
            destination = root / "pipeline"
            context = context_from_product(
                draft, destination, template_key="douyin-miaoshou-v1",
                image_text_language="zh-CN", requested_image_slot="00_product_main_text",
            )
            with patch("app.config.load_dotenv", return_value={}), patch(
                "app.generation.images.generate_product_main_image",
            ) as paid, patch("app.vision.reference_service.ensure_generation_references") as references:
                first = generate_images(context)
                self.assertEqual(first.status, StepStatus.SUCCEEDED)
                self.assertEqual(first.data["images"][0]["source_sha256"], original.sha256)
                plain = image_asset(corrected, AssetRole.GENERATED_MAIN_PLAIN)
                plain.origin, plain.slot = "generated", "00_product_main_plain"
                draft.assets.append(plain)
                # A later failed upload must not override the image accepted into the draft.
                (destination / "00_product_main_plain.response.json").write_text(json.dumps({
                    "ok": True, "output": str(candidate),
                }), encoding="utf-8")
                updated = context_from_product(
                    draft, destination, template_key="douyin-miaoshou-v1",
                    image_text_language="zh-CN", requested_image_slot="00_product_main_text",
                    force_image_generation=True, image_task_attempt=2,
                )
                self.assertEqual(updated.seed_images[0].resolve(), corrected.resolve())
                second = generate_images(updated)
                self.assertEqual(second.status, StepStatus.SUCCEEDED)
                result = second.data["images"][0]
                self.assertEqual(result["source_sha256"], plain.sha256)
                self.assertNotEqual(result["input_key"], first.data["images"][0]["input_key"])
                self.assertIn(".retry-2", result["output"])
                self.assertEqual(draft.assets[0].sha256, original.sha256)
                paid.assert_not_called()
                references.assert_not_called()
            plain.valid = False
            self.assertEqual(clean_main_source(draft, destination).resolve(), prepared.resolve())
            plain.valid = True
            corrected.unlink()
            self.assertEqual(clean_main_source(draft, destination).resolve(), prepared.resolve())

    def test_clean_source_tracing_never_reuses_labeled_output(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            text = root / "00_product_main_text.jpg"
            clean = root / "white.jpg"
            subject_image().save(text)
            subject_image().save(clean)
            labeled = image_asset(text, AssetRole.MAIN)
            labeled.origin, labeled.slot = "generated", "00_product_main_text"
            draft = ProductDraft(assets=[labeled])
            self.assertIsNone(clean_main_source(draft, root))
            (root / "image_input_audit.json").write_text(json.dumps({"main": str(clean)}), encoding="utf-8")
            self.assertEqual(clean_main_source(draft, root).resolve(), clean.resolve())
            plain = image_asset(clean, AssetRole.GENERATED_MAIN_PLAIN)
            plain.origin, plain.slot = "generated", "00_product_main_plain"
            draft.assets.append(plain)
            (root / "image_input_audit.json").write_text(json.dumps({"main": str(text)}), encoding="utf-8")
            self.assertEqual(clean_main_source(draft, root).resolve(), clean.resolve())
            draft.assets.pop()
            self.assertIsNone(clean_main_source(draft, root))

    def test_downstream_cache_changes_with_new_image_bytes_and_uploaded_urls(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            main = root / "white.jpg"
            subject_image().save(main)
            context = context_from_product(
                ProductDraft(assets=[image_asset(main, AssetRole.MAIN)]), root / "pipeline",
                template_key="douyin-miaoshou-v1", image_text_language="zh-CN",
            )
            generated = context.output_dir / "text.jpg"
            Image.new("RGB", (32, 32), "red").save(generated)
            (context.output_dir / "image_results.json").write_text(json.dumps([
                {"ok": True, "slot": "00_product_main_text", "output": str(generated)},
            ]), encoding="utf-8")
            first_upload = idempotency_key(context, StepName.UPLOAD_ASSETS)
            Image.new("RGB", (32, 32), "blue").save(generated)
            self.assertNotEqual(first_upload, idempotency_key(context, StepName.UPLOAD_ASSETS))
            uploaded = context.output_dir / "oss_assets.json"
            uploaded.write_text('{"url": "https://cdn.example/old.jpg"}', encoding="utf-8")
            first_export = idempotency_key(context, StepName.EXPORT_PRODUCT)
            uploaded.write_text('{"url": "https://cdn.example/new.jpg"}', encoding="utf-8")
            self.assertNotEqual(first_export, idempotency_key(context, StepName.EXPORT_PRODUCT))

    def test_saved_template_only_edits_reuse_plain_and_all_four_paid_details(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            main, reference = root / "white.jpg", root / "reference.jpg"
            prepared_reference = root / "reference-layout.jpg"
            subject_image().save(main)
            Image.new("RGB", (64, 64), "blue").save(reference)
            Image.new("RGB", (64, 64), "yellow").save(prepared_reference)
            draft = ProductDraft(
                main_image_title=SourceField(value="河狸盖个章", source=FieldSource.MANUAL),
                assets=[image_asset(main, AssetRole.MAIN)],
            )
            destination = root / "pipeline"
            context = context_from_product(draft, destination, template_key="douyin-miaoshou-v1", image_text_language="zh-CN")

            def select_references(**kwargs):
                (kwargs["destination"] / "reference_selection.json").write_text(json.dumps({
                    "selected_sources": [{"candidate_id": "one", "url": "https://example.test/ref", "file": str(reference)}],
                }), encoding="utf-8")
                return [prepared_reference]

            def generate(_config, _prompt, output, _images, **_kwargs):
                output.parent.mkdir(parents=True, exist_ok=True)
                Image.new("RGB", (64, 64), "green").save(output)
                return {"ok": True, "output": str(output)}

            with patch("app.config.load_dotenv", return_value={}), patch(
                "app.vision.reference_service.ensure_generation_references", side_effect=select_references,
            ), patch("app.generation.detail_content.prepare_detail_content_plan", return_value={}), patch(
                "app.generation.images.generate_detail_image", side_effect=generate,
            ) as paid:
                first = generate_images(context)
                self.assertEqual(first.status, StepStatus.SUCCEEDED)
                self.assertEqual(paid.call_count, 4)
                original_hashes = {item["slot"]: item["output_sha256"] for item in first.data["images"]}
                paid.reset_mock()
                draft.main_image_title.value = "河狸先盖个章"
                draft.material = SourceField(value="PETG", source=FieldSource.MANUAL)
                draft.version += 1
                updated = context_from_product(draft, destination, template_key="douyin-miaoshou-v1", image_text_language="zh-CN")
                second = generate_images(updated)
                self.assertEqual(second.status, StepStatus.SUCCEEDED)
                self.assertEqual(second.data["success_count"], 6)
                paid.assert_not_called()
                for item in second.data["images"]:
                    if item["slot"] == "00_product_main_text":
                        self.assertNotEqual(item["output_sha256"], original_hashes[item["slot"]])
                        self.assertEqual(item["rendered_title"]["text"], "河狸先盖个章")
                        self.assertEqual(item["footer"]["material"]["text"], "PETG")
                    else:
                        self.assertEqual(item["output_sha256"], original_hashes[item["slot"]])
                # The selected original image is sent to the model, even if its
                # prepared layout thumbnail is unchanged.
                paid.reset_mock()
                Image.new("RGB", (64, 64), "purple").save(reference)
                draft.version += 1
                changed_reference = context_from_product(
                    draft, destination, template_key="douyin-miaoshou-v1", image_text_language="zh-CN",
                )
                third = generate_images(changed_reference)
                self.assertEqual(third.status, StepStatus.SUCCEEDED)
                self.assertEqual(paid.call_count, 4)

