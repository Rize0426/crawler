"""批次 Excel 行数、阻塞隔离与模板版本测试。"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from openpyxl import load_workbook

from app.domain.contracts import Batch
from app.api.validation import validate_product
from app.export.batch_excel import VerifiedAssetUrls, export_batch, product_rows
from app.paths import IMPORT_MAPPING, IMPORT_TEMPLATE


FIXTURES = Path(__file__).parent / "fixtures"


def complete_product(product) -> None:
    product.title.value = "Valid Product"
    product.listing.english_title.value = "Valid Product"
    product.category_id.value = "100"
    product.brand_id.value = "200"
    product.weight.value = 1.2
    product.package_length.value = 10
    product.package_width.value = 20
    product.package_height.value = 30
    product.dangerous_goods_code.value = 0
    for sku in product.skus:
        sku.price.value = 19.9
        sku.stock.value = 10


class BatchExcelTests(unittest.TestCase):
    def test_form_data_only_fills_template_backed_fields(self) -> None:
        """视觉表单值回填标题、SKU 数值和描述，不把类目名称误当类目 ID。"""
        batch = Batch.model_validate_json((FIXTURES / "single_product_single_sku.json").read_text(encoding="utf-8"))
        product = batch.products[0]
        complete_product(product)
        product.title.value = ""
        product.listing.english_title.value = ""
        product.listing.description.value = ""
        product.skus[0].sku.value = ""
        product.skus[0].price.value = None
        product.skus[0].stock.value = None
        product.form_data = {
            "product_name": "视觉商品",
            "category": "水杯",
            "material": "不锈钢",
            "specifications": "500ml",
            "description": "可见描述",
            "selling_points": ["密封防漏"],
            "sku": "VISION-001",
            "price": "12.5",
            "inventory": "30",
        }
        assets = VerifiedAssetUrls(
            main="https://cdn.example/main.jpg", sku="https://cdn.example/sku.jpg",
            carousel=("https://cdn.example/carousel.jpg",), details=("https://cdn.example/detail.jpg",), verified=True,
        )
        rows, issues = product_rows(product, assets, first_excel_row=3)
        row = rows[0]
        self.assertEqual(row["title"], "视觉商品")
        self.assertEqual(row["category_id"], "100")
        self.assertEqual(row["sku"], "VISION-001")
        self.assertEqual(row["price"], 12.5)
        self.assertEqual(row["inventory"], 30)
        self.assertIn("不锈钢", row["description"])
        self.assertIn("500ml", row["description"])
        self.assertIn("可见描述", row["description"])
        self.assertFalse(issues)

    def test_three_products_four_skus_equal_four_rows(self) -> None:
        batch = Batch.model_validate_json((FIXTURES / "three_products_four_skus.json").read_text(encoding="utf-8"))
        assets = {}
        for product in batch.products:
            complete_product(product)
            assets[str(product.id)] = VerifiedAssetUrls(
                main="https://cdn.example/main.jpg", sku="https://cdn.example/sku.jpg",
                carousel=("https://cdn.example/carousel.jpg",), details=("https://cdn.example/detail.jpg",), verified=True,
            )
        with tempfile.TemporaryDirectory() as directory:
            report = export_batch(str(batch.id), batch.products, assets, Path(directory), IMPORT_TEMPLATE, IMPORT_MAPPING)
            workbook = load_workbook(report["artifacts"]["ready"], read_only=True)
            sheet = workbook["0"]
            values = [sheet.cell(row, 13).value for row in range(3, 7)]
            workbook.close()
        self.assertEqual(report["product_count"], 3)
        self.assertEqual(report["sku_count"], 4)
        self.assertEqual(report["import_ready_row_count"], 4)
        self.assertEqual(values, ["SKU-A", "SKU-B1", "SKU-B2", "SKU-C"])

    def test_blank_logistics_label_defaults_to_one(self) -> None:
        batch = Batch.model_validate_json((FIXTURES / "single_product_single_sku.json").read_text(encoding="utf-8"))
        product = batch.products[0]
        complete_product(product)
        product.dangerous_goods_code.value = None
        assets = VerifiedAssetUrls(
            main="https://cdn.example/main.jpg", sku="https://cdn.example/sku.jpg",
            carousel=("https://cdn.example/carousel.jpg",), details=("https://cdn.example/detail.jpg",), verified=True,
        )
        rows, issues = product_rows(product, assets, first_excel_row=3)
        self.assertEqual(rows[0]["dangerous_goods_code"], 1)
        self.assertNotIn("dangerous_goods_code", {issue.field for issue in validate_product(product)})
        self.assertFalse(any(issue.field == "dangerous_goods_code" for issue in issues))

    def test_generated_urls_fill_carousel_and_detail_columns(self) -> None:
        batch = Batch.model_validate_json((FIXTURES / "single_product_single_sku.json").read_text(encoding="utf-8"))
        product = batch.products[0]
        complete_product(product)
        generated_urls = ("https://cdn.example/feature.jpg", "https://cdn.example/detail.jpg")
        assets = VerifiedAssetUrls(
            main="https://cdn.example/main.jpg", sku="https://cdn.example/sku.jpg",
            carousel=generated_urls, details=generated_urls, verified=True,
        )
        rows, _ = product_rows(product, assets, first_excel_row=3)
        self.assertEqual(rows[0]["carousel_images"], "https://cdn.example/feature.jpg,https://cdn.example/detail.jpg")
        self.assertEqual(rows[0]["detail_images"], "https://cdn.example/feature.jpg,https://cdn.example/detail.jpg")

    def test_package_dimensions_convert_mm_to_cm_without_float_noise(self) -> None:
        batch = Batch.model_validate_json((FIXTURES / "single_product_single_sku.json").read_text(encoding="utf-8"))
        product = batch.products[0]
        complete_product(product)
        product.package_length.value = 1
        product.package_width.value = 125
        product.package_height.value = 30
        assets = VerifiedAssetUrls(
            main="https://cdn.example/main.jpg", sku="https://cdn.example/sku.jpg",
            carousel=("https://cdn.example/carousel.jpg",), details=("https://cdn.example/detail.jpg",), verified=True,
        )
        rows, _ = product_rows(product, assets, first_excel_row=3)
        self.assertEqual(rows[0]["package_dimensions_cm"], "0.1x12.5x3")

    def test_spec_2_image_url_fills_every_sku_row(self) -> None:
        batch = Batch.model_validate_json((FIXTURES / "three_products_four_skus.json").read_text(encoding="utf-8"))
        product = next(item for item in batch.products if len(item.skus) == 2)
        complete_product(product)
        assets = VerifiedAssetUrls(
            main="https://cdn.example/main.jpg", sku="https://cdn.example/sku.jpg",
            spec_2_image="https://cdn.example/dimensions.jpg", spec_2_requested=True,
            carousel=("https://cdn.example/carousel.jpg",), details=("https://cdn.example/detail.jpg",), verified=True,
        )
        with tempfile.TemporaryDirectory() as directory:
            report = export_batch(
                str(batch.id), [product], {str(product.id): assets}, Path(directory), IMPORT_TEMPLATE, IMPORT_MAPPING,
            )
            workbook = load_workbook(report["artifacts"]["ready"], read_only=True)
            sheet = workbook["0"]
            values = [sheet.cell(row, 10).value for row in range(3, 5)]
            workbook.close()
        self.assertEqual(values, ["https://cdn.example/dimensions.jpg"] * 2)

    def test_selected_spec_2_image_without_verified_url_blocks_ready_export(self) -> None:
        batch = Batch.model_validate_json((FIXTURES / "single_product_single_sku.json").read_text(encoding="utf-8"))
        product = batch.products[0]
        complete_product(product)
        assets = VerifiedAssetUrls(
            main="https://cdn.example/main.jpg", sku="https://cdn.example/sku.jpg",
            spec_2_requested=True, carousel=("https://cdn.example/carousel.jpg",),
            details=("https://cdn.example/detail.jpg",), verified=True,
        )
        rows, issues = product_rows(product, assets, first_excel_row=3)
        self.assertEqual(rows[0]["spec_2_image"], "")
        self.assertTrue(any(issue.code == "SPEC_2_IMAGE_UPLOAD_FAILED" for issue in issues))

    def test_blocked_product_only_appears_in_full_draft(self) -> None:
        batch = Batch.model_validate_json((FIXTURES / "single_product_single_sku.json").read_text(encoding="utf-8"))
        complete_product(batch.products[0])
        with tempfile.TemporaryDirectory() as directory:
            report = export_batch(str(batch.id), batch.products, {}, Path(directory), IMPORT_TEMPLATE, IMPORT_MAPPING)
            full_workbook = load_workbook(report["artifacts"]["full"], read_only=True)
            ready_workbook = load_workbook(report["artifacts"]["ready"], read_only=True)
            full = full_workbook["0"].cell(3, 13).value
            ready = ready_workbook["0"].cell(3, 13).value
            full_workbook.close()
            ready_workbook.close()
        self.assertEqual(full, "SKU-001")
        self.assertIsNone(ready)
        self.assertEqual(report["blocked_row_count"], 1)

    def test_template_hash_mismatch_stops_export(self) -> None:
        batch = Batch(name="test")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            mapping = json.loads(IMPORT_MAPPING.read_text(encoding="utf-8"))
            mapping["template_sha256"] = "0" * 64
            mapping_path = root / "mapping.json"
            mapping_path.write_text(json.dumps(mapping), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "IMPORT_TEMPLATE_VERSION_MISMATCH"):
                export_batch(str(batch.id), batch.products, {}, root, IMPORT_TEMPLATE, mapping_path)


if __name__ == "__main__":
    unittest.main()
