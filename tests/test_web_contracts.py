"""网页化计划 01-03 的契约、状态机、隔离和导入安全测试。"""

from __future__ import annotations

import json
import tempfile
import unittest
import zipfile
from types import SimpleNamespace
from uuid import uuid4
from pathlib import Path

from PIL import Image
from pydantic import ValidationError

from app.api.main import app
from app.api.validation import validate_product
from app.domain.contracts import AssetRole, Batch, InputAsset, ProductDraft, ProductStatus, SkuDraft, ValidationIssue
from app.domain.state_machine import ensure_product_transition
from app.export.templates import get_platform_template
from app.importers import apply_vision_form_data, import_loose_files, import_txt, import_zip, import_zips
from app.importers.service import import_content_sha256
from app.pipeline.context import PipelineContext, context_from_product
from app.pipeline.stages import validate_input
from app.api import routes as api_routes


FIXTURES = Path(__file__).parent / "fixtures"


class ContractTests(unittest.TestCase):
    def test_vision_form_data_fills_empty_listing_and_first_sku(self) -> None:
        """视觉表单只填空字段，保留现有 TXT/人工值并支持模板 SKU 数值列。"""
        product = ProductDraft()
        product.title.value = "已有标题"
        apply_vision_form_data(product, {
            "product_name": "模型标题",
            "description": "商品描述",
            "selling_points": ["卖点一"],
            "sku": "VISION-1",
            "price": "9.9",
            "inventory": "12",
            "category": "不应写入类目 ID",
        }, source_file="商品.txt")
        self.assertEqual(product.title.value, "已有标题")
        self.assertEqual(product.listing.description.value, "商品描述")
        self.assertEqual(product.listing.bullet_points[0].value, "卖点一")
        self.assertEqual(product.skus[0].sku.value, "VISION-1")
        self.assertEqual(product.skus[0].price.value, 9.9)
        self.assertEqual(product.skus[0].stock.value, 12)
        self.assertEqual(product.category_id.value, None)

    def test_unknown_status_is_rejected(self) -> None:
        with self.assertRaises(ValidationError):
            ProductDraft(status="unknown")

    def test_empty_sku_input_creates_one_empty_row(self) -> None:
        product = ProductDraft(skus=[])
        self.assertEqual(len(product.skus), 1)
        self.assertIsNone(product.skus[0].sku.value)

    def test_product_rejects_multiple_spec_2_images(self) -> None:
        assets = [
            InputAsset(
                role=AssetRole.SPEC_2_IMAGE, path=f"dimension-{index}.jpg", filename=f"dimension-{index}.jpg",
                mime_type="image/jpeg", width=100, height=100, sha256=str(index) * 64,
            )
            for index in (1, 2)
        ]
        with self.assertRaisesRegex(ValidationError, "每个商品只能选择一张规格2"):
            ProductDraft(assets=assets)

    def test_legacy_asset_roles_are_normalized(self) -> None:
        base = {
            "path": "legacy.jpg", "filename": "legacy.jpg", "mime_type": "image/jpeg",
            "width": 100, "height": 100, "sha256": "a" * 64,
        }
        self.assertEqual(InputAsset(role="feature", **base).role, AssetRole.DETAIL)
        self.assertEqual(InputAsset(role="front", **base).role, AssetRole.OTHER)

    def test_confirm_validation_enforces_web_field_rules(self) -> None:
        product = ProductDraft()
        product.title.value = "中文短标题"
        product.spu.value = "SPU-1"
        product.category_id.value = "100000"
        product.brand_id.value = "brand"
        product.weight.value = 1
        product.package_length.value = 10
        product.package_width.value = 20
        product.package_height.value = 30
        product.assets = [InputAsset(
            role="main", path="main.jpg", filename="main.jpg", mime_type="image/jpeg",
            width=100, height=100, sha256="b" * 64,
        )]
        product.skus[0].sku.value = "S" * 151
        product.skus[0].price.value = 1
        product.skus[0].stock.value = 100000
        product.skus[0].spec_1.value = "color：Black"
        product.skus[0].spec_2.value = "size:"
        codes = {issue.code for issue in validate_product(product)}
        self.assertTrue({"TITLE_FORMAT", "ID_FORMAT", "SKU_TOO_LONG", "STOCK_FORMAT", "SPEC_FORMAT"} <= codes)

    def test_openapi_contains_single_image_and_result_routes(self) -> None:
        paths = app.openapi()["paths"]
        self.assertIn("/api/v1/single-image-jobs", paths)
        self.assertIn("/api/v1/single-image-jobs/{job_id}/retry", paths)
        self.assertIn("/api/v1/batches/{batch_id}/validated-result.xlsx", paths)
        self.assertIn("/api/v1/files/{file_id}", paths)

    def test_single_image_response_keeps_language_specific_description_fields(self) -> None:
        """中文单图任务响应不得把图生文结果错误筛成英文键。"""

        job = SimpleNamespace(
            id=uuid4(), status="completed", image_text_language="zh-CN", upload_to_oss=False,
            stage_snapshot={"description": {
                "product_title_zh": "保温水壶",
                "search_keyword_zh": "保温水壶",
                "product_description_zh": "带盖保温水壶",
                "exact_search_queries_zh": ["保温水壶"],
                "reference_search_queries_zh": ["便携水壶"],
                "must_have_terms_zh": ["水壶"],
                "hard_exclusions_zh": ["奶瓶"],
            }}, result={}, retry_count=0, next_retry_at=None,
            error_code=None, error_message=None,
        )

        class EmptyDb:
            def scalars(self, _query):
                return _Values([])

        class _Values:
            def __init__(self, values):
                self.values = values

            def all(self):
                return self.values

        response = api_routes._single_job_response(EmptyDb(), job)
        self.assertEqual(response.stage_snapshot["description"]["product_title_zh"], "保温水壶")
        self.assertNotIn("product_title_en", response.stage_snapshot["description"])

    def test_fixture_counts_distinguish_products_and_skus(self) -> None:
        expected = [(1, 1), (1, 2), (3, 4)]
        for fixture, counts in zip(sorted(FIXTURES.glob("*.json")), expected):
            batch = Batch.model_validate_json(fixture.read_text(encoding="utf-8"))
            self.assertEqual((batch.product_count, batch.sku_count), counts)

    def test_issue_locates_product_sku_and_field(self) -> None:
        product = ProductDraft(skus=[SkuDraft()])
        issue = ValidationIssue(
            level="error", code="SKU_REQUIRED", message="SKU不能为空",
            product_id=product.id, sku="", field="skus.0.sku",
        )
        self.assertEqual(issue.product_id, product.id)
        self.assertEqual(issue.field, "skus.0.sku")

    def test_state_machine_rejects_skipped_stage(self) -> None:
        ensure_product_transition(ProductStatus.DRAFT, ProductStatus.READY)
        with self.assertRaises(ValueError):
            ensure_product_transition(ProductStatus.DRAFT, ProductStatus.GENERATING_COPY)


class ImporterTests(unittest.TestCase):
    def test_import_hash_ignores_loose_file_order(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            first = root / "first"
            second = root / "second"
            first.mkdir()
            second.mkdir()
            (first / "source-001.txt").write_text("same text", encoding="utf-8")
            (first / "source-002.json").write_text('{"spu":"A"}', encoding="utf-8")
            (second / "source-001.json").write_text('{"spu":"A"}', encoding="utf-8")
            (second / "source-002.txt").write_text("same text", encoding="utf-8")
            self.assertEqual(import_content_sha256(first), import_content_sha256(second))

    def test_loose_images_and_txt_form_one_product(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            text = root / "listing.txt"
            text.write_text("标题：Travel Bottle", encoding="utf-8")
            first = root / "front.png"
            second = root / "side.png"
            Image.new("RGB", (24, 24), "red").save(first)
            Image.new("RGB", (24, 24), "blue").save(second)
            product = import_loose_files([first, text, second])
            self.assertEqual(product.title.value, "Travel Bottle")
            self.assertEqual(len(product.assets), 2)
            self.assertEqual([asset.position for asset in product.assets], [0, 1])

    def test_utf8_and_gbk_txt(self) -> None:
        for encoding in ("utf-8-sig", "gbk"):
            with self.subTest(encoding=encoding), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "listing.txt"
                path.write_bytes("标题：Travel Bottle\n1. Keeps drinks cold\n2. Leak resistant".encode(encoding))
                product = import_txt(path)
                self.assertEqual(product.listing.english_title.value, "Travel Bottle")
                self.assertEqual(product.listing.bullet_points[1].value, "Leak resistant")

    def test_bilingual_listing_uses_english_sections_and_expands_skus(self) -> None:
        """英文 Listing 严格取英文区块，并按 TXT 中的 SKU 块生成多个变体。"""
        content = """【建议标题｜中文】
中文标题不应写入英文栏位

【Suggested Title | English】
English Wand Title

【五点描述｜中文】
1. 中文卖点

【Bullet Points | English】
1. English bullet one
2. English bullet two

【产品描述｜中文】
中文描述不应写入英文产品描述

【Product Description | English】
English product description

【搜索词建议｜中文】
中文搜索词

【Search Terms | English】
english search terms

【属性建议】

商品SKU编号：SKU-001-S
规格1："size:small"
商品SKU-001-S价格：20(RMB)
商品SKU-001-S库存：100(个）

商品SKU编号：SKU-001-M
规格1："size:medium"
商品SKU-001-M价格：20(RMB)
商品SKU-001-M库存：100(个）
"""
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "listing.txt"
            path.write_text(content, encoding="utf-8")
            product = import_txt(path)

        self.assertEqual(product.title.value, "English Wand Title")
        self.assertEqual(product.listing.english_title.value, "English Wand Title")
        self.assertEqual(product.listing.description.value, "English product description")
        self.assertEqual(product.listing.search_terms.value, "english search terms")
        self.assertEqual([item.sku.value for item in product.skus], ["SKU-001-S", "SKU-001-M"])
        self.assertEqual([item.spec_1.value for item in product.skus], ["size:small", "size:medium"])
        self.assertEqual([item.price.value for item in product.skus], [20, 20])
        self.assertEqual([item.stock.value for item in product.skus], [100, 100])

    def test_json_dimensions_require_unit_and_normalize_to_mm(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "facts.json"
            path.write_text('{"package_length":12.5,"package_width":2,"package_height":3}', encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "DIMENSION_UNIT_REQUIRED"):
                from app.importers import import_json
                import_json(path)
            path.write_text('{"dimension_unit":"cm","package_length":12.5,"package_width":2,"package_height":3}', encoding="utf-8")
            from app.importers import import_json
            product = import_json(path)
            self.assertEqual(product.package_length.value, 125)
            self.assertEqual(product.package_width.value, 20)

    def test_manual_value_is_not_overwritten(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "listing.txt"
            path.write_text("标题：Imported Title", encoding="utf-8")
            product = ProductDraft()
            product.listing.english_title.value = "Manual Title"
            product.listing.english_title.source = "manual"
            result = import_txt(path, product)
            self.assertEqual(result.listing.english_title.value, "Manual Title")
            self.assertIn("listing.english_title", result.conflicts)

    def test_chinese_generic_title_does_not_fill_english_listing_field(self) -> None:
        """缺少 English 区块时，中文通用标题不能伪装成英文标题。"""
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "listing.txt"
            path.write_text("标题：中文商品标题", encoding="utf-8")
            product = import_txt(path)
        self.assertIsNone(product.title.value)
        self.assertIsNone(product.listing.english_title.value)

    def test_zip_path_traversal_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            archive = root / "bad.zip"
            with zipfile.ZipFile(archive, "w") as output:
                output.writestr("../escape.txt", "bad")
            with self.assertRaisesRegex(ValueError, "ZIP_PATH_TRAVERSAL"):
                import_zip(archive, root / "product")

    def test_multi_zip_products_are_isolated(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            archives: list[Path] = []
            for index, color in enumerate(("red", "blue"), 1):
                image = root / f"image-{index}.png"
                Image.new("RGB", (24, 24), color).save(image)
                archive = root / f"product-{index}.zip"
                with zipfile.ZipFile(archive, "w") as output:
                    output.writestr("listing.txt", f"标题：Product {index}")
                    output.write(image, "main.png")
                archives.append(archive)
            products = import_zips(archives, root / "imports")
            self.assertEqual([item.title.value for item in products], ["Product 1", "Product 2"])
            self.assertNotEqual(products[0].assets[0].sha256, products[1].assets[0].sha256)
            self.assertNotEqual(Path(products[0].assets[0].path).parent, Path(products[1].assets[0].path).parent)


class PipelineIsolationTests(unittest.TestCase):
    def test_product_context_uses_registered_template(self) -> None:
        template = get_platform_template("amazon-us-v1")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            image = root / "main.png"
            Image.new("RGB", (16, 16), "white").save(image)
            product = ProductDraft()
            product.listing.english_title.value = "Travel Bottle"
            from app.importers.service import _asset

            product.assets = [_asset(image, "main")]
            context = context_from_product(product, root / "output")
            self.assertEqual(context.import_template_path, template.template_path)
            self.assertIn("Travel Bottle", context.seed_listing_path.read_text(encoding="utf-8"))
            product.listing.english_title.value = "Optimized Title"
            context_from_product(product, root / "output")
            self.assertNotIn("Optimized Title", context.seed_listing_path.read_text(encoding="utf-8"))

    def test_stage_manifest_is_reused_for_same_product_input(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            listing = root / "listing.txt"
            guide = root / "guide.txt"
            facts = root / "facts.json"
            template = root / "template.xlsx"
            mapping = root / "mapping.json"
            prompt = root / "prompt.txt"
            modules = root / "modules.json"
            for path in (listing, guide, facts, template, mapping, prompt, modules):
                path.write_text("{}", encoding="utf-8")
            image = root / "main.png"
            Image.new("RGB", (16, 16), "white").save(image)
            context = PipelineContext(
                seed_listing_path=listing, asset_guide_path=guide, seed_images=[image],
                product_facts_path=facts, import_template_path=template, import_mapping_path=mapping,
                image_prompt_path=prompt, image_modules_path=modules, output_dir=root / "output",
            )
            first = validate_input(context)
            second = validate_input(context)
            self.assertFalse(first.reused)
            self.assertTrue(second.reused)


if __name__ == "__main__":
    unittest.main()
