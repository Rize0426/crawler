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
    product.product_length.value = 10
    product.product_width.value = 20
    product.product_height.value = 30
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

    def test_cleared_manual_listing_does_not_restore_legacy_form_copy(self) -> None:
        from app.domain.contracts import FieldSource

        batch = Batch.model_validate_json((FIXTURES / "single_product_single_sku.json").read_text(encoding="utf-8"))
        product = batch.products[0]
        complete_product(product)
        product.form_data.update(description="Obsolete description", selling_points=["Obsolete bullet"])
        for target in [*product.listing.bullet_points, product.listing.description]:
            target.value, target.source, target.confirmed = "", FieldSource.MANUAL, True
        rows, _ = product_rows(product, VerifiedAssetUrls(), first_excel_row=3)
        self.assertEqual(rows[0]["description"], "")

    def test_export_uses_the_visible_published_listing_title_before_the_original_name(self) -> None:
        batch = Batch.model_validate_json((FIXTURES / "single_product_single_sku.json").read_text(encoding="utf-8"))
        product = batch.products[0]
        complete_product(product)
        product.title.value = "Original source name"
        product.listing.english_title.value = "Confirmed Published English Product Title"
        rows, _ = product_rows(product, VerifiedAssetUrls(), first_excel_row=3)
        self.assertEqual(rows[0]["title"], "Confirmed Published English Product Title")
        product.listing.english_title.value = ""
        rows, _ = product_rows(product, VerifiedAssetUrls(), first_excel_row=3)
        self.assertEqual(rows[0]["title"], "Original source name")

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

    def test_product_dimensions_convert_mm_to_cm_without_float_noise(self) -> None:
        batch = Batch.model_validate_json((FIXTURES / "single_product_single_sku.json").read_text(encoding="utf-8"))
        product = batch.products[0]
        complete_product(product)
        product.product_length.value = 1
        product.product_width.value = 125
        product.product_height.value = 30
        assets = VerifiedAssetUrls(
            main="https://cdn.example/main.jpg", sku="https://cdn.example/sku.jpg",
            carousel=("https://cdn.example/carousel.jpg",), details=("https://cdn.example/detail.jpg",), verified=True,
        )
        rows, _ = product_rows(product, assets, first_excel_row=3)
        self.assertEqual(rows[0]["product_dimensions_cm"], "0.1x12.5x3")

    def test_variant_images_are_mapped_per_sku_without_cross_talk(self) -> None:
        batch = Batch.model_validate_json((FIXTURES / "three_products_four_skus.json").read_text(encoding="utf-8"))
        product = next(item for item in batch.products if len(item.skus) == 2)
        complete_product(product)
        for index, sku in enumerate(product.skus, 1):
            sku.spec_1.value = f"color:Color {index}"
            sku.spec_2.value = f"size:Size {index}"
            sku.spec_3.value = f"style:Style {index}"
        product.skus[0].upload_sku_image = True
        spec_images = {
            str(sku.id): {
                slot: f"https://cdn.example/{sku.sku.value}-spec-{slot}.jpg"
                for slot in (1, 2, 3)
            }
            for sku in product.skus
        }
        assets = VerifiedAssetUrls(
            main="https://cdn.example/main.jpg",
            sku_by_id={
                str(sku.id): f"https://cdn.example/{sku.sku.value}-sku.jpg"
                for sku in product.skus
            },
            spec_images_by_sku=spec_images,
            spec_requested_by_sku={str(sku.id): {1, 2, 3} for sku in product.skus},
            carousel=("https://cdn.example/carousel.jpg",), details=("https://cdn.example/detail.jpg",), verified=True,
        )
        with tempfile.TemporaryDirectory() as directory:
            report = export_batch(
                str(batch.id), [product], {str(product.id): assets}, Path(directory), IMPORT_TEMPLATE, IMPORT_MAPPING,
            )
            workbook = load_workbook(report["artifacts"]["ready"], read_only=True)
            sheet = workbook["0"]
            values = [
                tuple(sheet.cell(row, column).value for column in (8, 10, 12, 14))
                for row in range(3, 5)
            ]
            workbook.close()
        self.assertEqual(values, [
            (*tuple(spec_images[str(product.skus[0].id)][slot] for slot in (1, 2, 3)),
             f"https://cdn.example/{product.skus[0].sku.value}-sku.jpg"),
            (*tuple(spec_images[str(product.skus[1].id)][slot] for slot in (1, 2, 3)), None),
        ])

    def test_legacy_global_variant_urls_do_not_fallback_into_sku_rows(self) -> None:
        batch = Batch.model_validate_json((FIXTURES / "single_product_single_sku.json").read_text(encoding="utf-8"))
        product = batch.products[0]
        complete_product(product)
        sku = product.skus[0]
        sku.upload_sku_image = True
        sku.spec_2.value = "size:Medium"
        sku_id = str(sku.id)
        assets = VerifiedAssetUrls(
            main="https://cdn.example/main.jpg", sku="https://cdn.example/global-sku.jpg",
            spec_2_image="https://cdn.example/global-spec-2.jpg", spec_2_requested=True,
            spec_requested_by_sku={sku_id: {2}},
            carousel=("https://cdn.example/carousel.jpg",),
            details=("https://cdn.example/detail.jpg",), verified=True,
        )
        rows, issues = product_rows(product, assets, first_excel_row=3)
        self.assertEqual(rows[0]["sku_image"], "")
        self.assertEqual(rows[0]["spec_2_image"], "")
        self.assertEqual(
            {issue.code for issue in issues if issue.field in {"sku_image", "spec_2_image"}},
            {"SKU_IMAGE_UPLOAD_FAILED", "SPEC_2_IMAGE_UPLOAD_FAILED"},
        )

    def test_whitespace_only_specs_never_export_spec_images(self) -> None:
        batch = Batch.model_validate_json((FIXTURES / "single_product_single_sku.json").read_text(encoding="utf-8"))
        product = batch.products[0]
        complete_product(product)
        sku = product.skus[0]
        for index in (1, 2, 3):
            getattr(sku, f"spec_{index}").value = " \t "
        sku_id = str(sku.id)
        assets = VerifiedAssetUrls(
            main="https://cdn.example/main.jpg",
            spec_images_by_sku={
                sku_id: {
                    index: f"https://cdn.example/spec-{index}.jpg"
                    for index in (1, 2, 3)
                }
            },
            spec_requested_by_sku={sku_id: {1, 2, 3}}, carousel=("https://cdn.example/carousel.jpg",),
            details=("https://cdn.example/detail.jpg",), verified=True,
        )
        rows, issues = product_rows(product, assets, first_excel_row=3)
        self.assertEqual(
            [rows[0][f"spec_{index}_image"] for index in (1, 2, 3)],
            ["", "", ""],
        )
        self.assertFalse(any(
            issue.field in {"spec_1_image", "spec_2_image", "spec_3_image"}
            for issue in issues
        ))
        with tempfile.TemporaryDirectory() as directory:
            report = export_batch(
                str(batch.id), [product], {str(product.id): assets},
                Path(directory), IMPORT_TEMPLATE, IMPORT_MAPPING,
            )
            workbook = load_workbook(report["artifacts"]["ready"], read_only=True)
            exported = [workbook["0"].cell(3, column).value for column in (8, 10, 12)]
            workbook.close()
        self.assertEqual(exported, [None, None, None])

    def test_selected_spec_image_without_verified_url_blocks_ready_export(self) -> None:
        batch = Batch.model_validate_json((FIXTURES / "single_product_single_sku.json").read_text(encoding="utf-8"))
        product = batch.products[0]
        complete_product(product)
        product.skus[0].spec_1.value = "color:Black"
        sku_id = str(product.skus[0].id)
        assets = VerifiedAssetUrls(
            main="https://cdn.example/main.jpg", spec_requested_by_sku={sku_id: {1}},
            carousel=("https://cdn.example/carousel.jpg",),
            details=("https://cdn.example/detail.jpg",), verified=True,
        )
        rows, issues = product_rows(product, assets, first_excel_row=3)
        self.assertEqual(rows[0]["spec_1_image"], "")
        self.assertTrue(any(issue.code == "SPEC_1_IMAGE_UPLOAD_FAILED" for issue in issues))

    def test_sku_image_is_optional_and_blank_by_default(self) -> None:
        batch = Batch.model_validate_json((FIXTURES / "single_product_single_sku.json").read_text(encoding="utf-8"))
        product = batch.products[0]
        complete_product(product)
        assets = VerifiedAssetUrls(
            main="https://cdn.example/main.jpg",
            carousel=("https://cdn.example/carousel.jpg",),
            details=("https://cdn.example/detail.jpg",), verified=True,
        )
        rows, issues = product_rows(product, assets, first_excel_row=3)
        self.assertEqual(rows[0]["sku_image"], "")
        self.assertFalse(any(issue.field == "sku_image" for issue in issues))
        with tempfile.TemporaryDirectory() as directory:
            report = export_batch(
                str(batch.id), [product], {str(product.id): assets},
                Path(directory), IMPORT_TEMPLATE, IMPORT_MAPPING,
            )
            workbook = load_workbook(report["artifacts"]["ready"], read_only=True)
            exported = workbook["0"].cell(3, 14).value
            workbook.close()
        self.assertEqual(report["import_ready_row_count"], 1)
        self.assertIsNone(exported)

    def test_selected_sku_image_uses_only_its_sku_url(self) -> None:
        batch = Batch.model_validate_json((FIXTURES / "single_product_single_sku.json").read_text(encoding="utf-8"))
        product = batch.products[0]
        complete_product(product)
        product.skus[0].upload_sku_image = True
        sku_id = str(product.skus[0].id)
        assets = VerifiedAssetUrls(
            main="https://cdn.example/main.jpg",
            sku_by_id={sku_id: "https://cdn.example/sku.jpg"},
            carousel=("https://cdn.example/carousel.jpg",),
            details=("https://cdn.example/detail.jpg",), verified=True,
        )
        rows, issues = product_rows(product, assets, first_excel_row=3)
        self.assertEqual(rows[0]["sku_image"], "https://cdn.example/sku.jpg")
        self.assertFalse(any(issue.field == "sku_image" for issue in issues))

    def test_selected_sku_image_without_verified_url_blocks_export(self) -> None:
        batch = Batch.model_validate_json((FIXTURES / "single_product_single_sku.json").read_text(encoding="utf-8"))
        product = batch.products[0]
        complete_product(product)
        product.skus[0].upload_sku_image = True
        assets = VerifiedAssetUrls(
            main="https://cdn.example/main.jpg",
            carousel=("https://cdn.example/carousel.jpg",),
            details=("https://cdn.example/detail.jpg",), verified=True,
        )
        rows, issues = product_rows(product, assets, first_excel_row=3)
        self.assertEqual(rows[0]["sku_image"], "")
        self.assertTrue(any(issue.code == "SKU_IMAGE_UPLOAD_FAILED" for issue in issues))

    def test_mapping_does_not_require_optional_sku_image(self) -> None:
        mapping = json.loads(IMPORT_MAPPING.read_text(encoding="utf-8"))
        self.assertNotIn("sku_image", mapping["required_for_import"])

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
