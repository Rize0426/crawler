"""Cross-border typography must fit English copy without changing other templates."""

from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from PIL import Image, ImageChops, ImageDraw

from app.domain.contracts import AssetRole, ProductDraft, StepName
from app.generation.crossborder import MAX_BYTES, OUTPUT_SIZE, image_problem
from app.generation.crossborder_main_template import FOOTER_BOXES, SUBTITLE_BOX, TITLE_BOX
from app.generation.images import generate_local_product_main_image
from app.generation.main_template import ROOT, render_template, template_fingerprint
from app.pipeline.context import context_from_product
from app.pipeline.stages import idempotency_key
from app.product_processing import image_asset


def subject_image():
    image = Image.new("RGB", (360, 360), "white")
    ImageDraw.Draw(image).rounded_rectangle((70, 45, 290, 320), radius=15, fill="#ac733a")
    return image


def fields(**overrides):
    return {
        "language": "en", "main_image_title": "Camera Figure",
        "main_image_subtitle": "Moving Lens Cover", "material": "PLA",
        "component_colors": ["Blue", "Yellow"], "dimensions_mm": [74, 65, 75],
        **overrides,
    }


class CrossborderMainTemplateTests(TestCase):
    def assert_fits(self, metadata):
        left, top, right, bottom = metadata["rendered_box"]
        box = metadata["box"]
        self.assertTrue(box[0] <= left < right <= box[2], metadata)
        self.assertTrue(box[1] <= top < bottom <= box[3], metadata)
        self.assertLessEqual(len(metadata["lines"]), 2)
        self.assertEqual(" ".join(metadata["lines"]), metadata["text"])

    def test_short_and_long_copy_fit_without_truncation_or_overlapping_fields(self):
        cases = (
            fields(),
            fields(main_image_title="3D Printed Articulated Camera Desk Figure",
                   main_image_subtitle="Press the Button to Lift the Moving Lens Cover",
                   material="PLA Plastic", component_colors=["Midnight Blue", "Warm Yellow", "Cream White"],
                   dimensions_mm=[123.5, 86.25, 172]),
            fields(main_image_title="Playful gyroscope: 3D-printed figure",
                   main_image_subtitle="", component_colors=[]),
        )
        for values in cases:
            with self.subTest(title=values["main_image_title"]):
                image, metadata = render_template(subject_image(), values)
                self.assertEqual(image.size, OUTPUT_SIZE)
                for key, box in (("title", TITLE_BOX), ("subtitle", SUBTITLE_BOX)):
                    item = metadata[f"rendered_{key}"]
                    self.assertEqual(item["box"], box)
                    if item["text"]:
                        self.assert_fits(item)
                self.assertEqual(metadata["rendered_title"]["text"], values["main_image_title"])
                self.assertEqual(metadata["rendered_subtitle"]["text"], values["main_image_subtitle"])
                for name, item in metadata["footer"].items():
                    self.assertEqual(item["box"], FOOTER_BOXES[name])
                    if item["text"]:
                        self.assert_fits(item)
                    self.assert_fits(item["label"])
                    self.assertLess(item["label"]["box"][3], item["box"][1])
                self.assertEqual(metadata["footer"]["colors"]["text"], " / ".join(values["component_colors"]))
                self.assertEqual(metadata["footer"]["material"]["text"], values["material"])
        _, long_metadata = render_template(subject_image(), cases[1])
        self.assertEqual(len(long_metadata["rendered_title"]["lines"]), 2)
        self.assertGreaterEqual(long_metadata["rendered_subtitle"]["font_size"], 22)
        self.assertEqual(long_metadata["footer"]["dimensions"]["text"], "Approx. 123.5×86.25×172 mm")

    def test_blank_fields_remain_blank_and_background_labels_are_replaced(self):
        image, metadata = render_template(subject_image(), fields(
            main_image_title="", main_image_subtitle="", material="", component_colors=[],
            dimensions_mm=[74, None, 75],
        ))
        for item in (metadata["rendered_title"], metadata["rendered_subtitle"], *metadata["footer"].values()):
            self.assertEqual(item["text"], "")
            self.assertIsNone(item["rendered_box"])
        self.assertEqual([item["label"]["text"] for item in metadata["footer"].values()],
                         ["Material", "Color", "Size"])
        with Image.open(ROOT / "template-background.png") as source:
            background = source.convert("RGB").resize(OUTPUT_SIZE, Image.Resampling.LANCZOS)
        self.assertIsNone(ImageChops.difference(image.crop((120, 30, 900, 190)),
                                               background.crop((120, 30, 900, 190))).getbbox())

    def test_invalid_dimensions_and_excessive_copy_fail_explicitly(self):
        for dimensions in ([0, 1, 2], [-1, 1, 2], ["NaN", 1, 2], ["Infinity", 1, 2], ["invalid", 1, 2]):
            with self.subTest(dimensions=dimensions), self.assertRaises(ValueError):
                render_template(subject_image(), fields(dimensions_mm=dimensions))
        with self.assertRaisesRegex(ValueError, "too long"):
            render_template(subject_image(), fields(main_image_title="Unbreakable" * 100))

    def test_offline_local_generation_keeps_square_size_and_compression_limit(self):
        with TemporaryDirectory() as directory, patch(
            "app.generation.images.generate_detail_image", side_effect=AssertionError("No image service"),
        ), patch("app.http_client.http_json", side_effect=AssertionError("No network")):
            root = Path(directory)
            source = root / "source.jpg"
            subject_image().save(source)
            result = generate_local_product_main_image(
                root / "main.jpg", source, slot="00_product_main_text", template_fields=fields(),
                output_size=OUTPUT_SIZE, max_output_bytes=MAX_BYTES,
            )
            self.assertTrue(result["ok"], result)
            self.assertEqual((result["width"], result["height"]), OUTPUT_SIZE)
            self.assertLessEqual(result["file_size_bytes"], MAX_BYTES)
            self.assertFalse(image_problem(result["output"]))
            self.assertEqual(result["attempts"], 0)
            self.assertEqual(result["template"]["renderer"], "orange-frame-en-v2")

    def test_new_renderer_is_not_called_for_domestic_or_unspecified_language(self):
        with patch("app.generation.crossborder_main_template.render_crossborder_template",
                   side_effect=AssertionError("English renderer must remain isolated")):
            for language in (None, "zh-CN"):
                values = fields(main_image_title="河狸盖个章", main_image_subtitle="创意按压摆件",
                                component_colors=["蓝", "黄"])
                if language is None:
                    values.pop("language")
                else:
                    values["language"] = language
                image, metadata = render_template(subject_image(), values)
                self.assertEqual(image.size, (480, 480))
                self.assertEqual(metadata["template"]["renderer"], "orange-frame-arc-v3")
                self.assertEqual(metadata["footer"]["dimensions"]["text"], "约 74×65×75 mm")

    def test_english_renderer_version_invalidates_only_crossborder_stage_cache(self):
        self.assertEqual(template_fingerprint()["renderer"], "orange-frame-arc-v3")
        self.assertNotEqual(template_fingerprint()["renderer"], template_fingerprint("en")["renderer"])
        with TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.jpg"
            subject_image().save(source)
            draft = ProductDraft(
                title={"value": "Camera Figure"}, main_image_title={"value": "Camera Figure"},
                main_image_subtitle={"value": "Moving Lens Cover"},
                assets=[image_asset(source, AssetRole.MAIN)],
            )
            for template, language in (("miaoshou-crossborder-v1", "en"),
                                       ("douyin-miaoshou-v1", "zh-CN"), ("amazon-us-v1", "en")):
                with self.subTest(template=template):
                    context = context_from_product(draft, root / template, template_key=template,
                                                   image_text_language=language)
                    before = idempotency_key(context, StepName.GENERATE_IMAGES)
                    domestic_fingerprint = template_fingerprint()
                    with patch("app.generation.crossborder_main_template.RENDERER_VERSION", "future-en-version"):
                        after = idempotency_key(context, StepName.GENERATE_IMAGES)
                        self.assertEqual(template_fingerprint(), domestic_fingerprint)
                    self.assertEqual(before != after, template == "miaoshou-crossborder-v1")
