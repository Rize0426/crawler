"""批次 SKU 图片与规格图片输入校验测试。"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from uuid import uuid4

from openpyxl import load_workbook

from app.api.validation import validate_product
from app.domain.contracts import AssetRole, InputAsset, ProductDraft
from app.export.excel import write_import_draft
from app.importers.service import import_json


def image_asset(role: AssetRole, *, sku_id=None) -> InputAsset:
    """构造不依赖真实文件的领域图片，便于聚焦关联规则。"""

    return InputAsset(
        role=role,
        path="image.jpg",
        filename="image.jpg",
        mime_type="image/jpeg",
        width=100,
        height=100,
        sha256="a" * 64,
        sku_id=sku_id,
    )


class BatchImageValidationTests(unittest.TestCase):
    def test_sku_image_is_opt_in_and_defaults_to_disabled(self) -> None:
        product = ProductDraft()
        self.assertFalse(product.skus[0].upload_sku_image)
        self.assertNotIn("SKU_IMAGE_REQUIRED", {item.code for item in validate_product(product)})

    def test_enabled_sku_image_requires_linked_asset(self) -> None:
        product = ProductDraft()
        product.skus[0].upload_sku_image = True
        issues = validate_product(product)
        self.assertIn("SKU_IMAGE_REQUIRED", {item.code for item in issues})

    def test_slotted_image_requires_existing_sku_link(self) -> None:
        product = ProductDraft(assets=[image_asset(AssetRole.SPEC_1_IMAGE)])
        issues = validate_product(product)
        self.assertIn("IMAGE_SKU_REQUIRED", {item.code for item in issues})

    def test_spec_image_requires_corresponding_spec_value(self) -> None:
        product = ProductDraft()
        sku = product.skus[0]
        product.assets = [image_asset(AssetRole.SPEC_2_IMAGE, sku_id=sku.id)]
        issues = validate_product(product)
        self.assertIn("SPEC_IMAGE_WITHOUT_VALUE", {item.code for item in issues})

    def test_slotted_image_rejects_deleted_sku_reference(self) -> None:
        product = ProductDraft(assets=[image_asset(AssetRole.SKU, sku_id=uuid4())])
        issues = validate_product(product)
        self.assertIn("IMAGE_SKU_NOT_FOUND", {item.code for item in issues})

    def test_json_import_accepts_only_explicit_boolean_upload_flag(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            valid_path = Path(directory) / "valid.json"
            valid_path.write_text(json.dumps({
                "skus": [{"sku": "SKU-1", "upload_sku_image": True}],
            }), encoding="utf-8")
            product = import_json(valid_path)
            self.assertTrue(product.skus[0].upload_sku_image)

            invalid_path = Path(directory) / "invalid.json"
            invalid_path.write_text(json.dumps({
                "skus": [{"sku": "SKU-1", "upload_sku_image": "false"}],
            }), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "SKU_IMAGE_UPLOAD_FLAG_INVALID"):
                import_json(invalid_path)

    def test_legacy_export_keeps_variant_images_in_their_own_columns(self) -> None:
        listing = {"title": "A Valid Product Title", "bullet_points": [], "description": ""}
        facts = {
            "spu": "SPU-1", "category_id": "1", "weight_kg": 1,
            "product_dimensions_cm": "1x1x1", "brand_id": "1", "dangerous_goods_code": 1,
            "skus": [{
                "id": "sku-1", "sku": "SKU-1", "spec_1": "size:Small", "spec_2": "",
                "spec_3": "", "price": 10, "inventory": 1, "upload_sku_image": False,
            }],
        }
        main_url = "https://cdn.example/main.jpg"
        detail_url = "https://cdn.example/detail.jpg"
        spec_url = "https://cdn.example/spec-1.jpg"
        sku_url = "https://cdn.example/sku-1.jpg"
        asset_bundle = {
            "main": {"ok": True, "public_url": main_url},
            "aggregated_main": main_url,
            "detail_images": [main_url, detail_url],
            "public_access_complete": True,
            "all_input_assets": [
                {"ok": True, "role": "main", "public_url": main_url},
                {"ok": True, "role": "spec_1_image", "sku_id": "sku-1", "public_url": spec_url},
                {"ok": True, "role": "spec_2_image", "sku_id": "sku-1", "public_url": "https://cdn.example/spec-2.jpg"},
                {"ok": True, "role": "sku", "sku_id": "sku-1", "public_url": sku_url},
            ],
            "details": [{"ok": True, "role": "detail", "public_url": detail_url}],
        }
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "result.xlsx"
            write_import_draft(output, listing, [], facts=facts, asset_bundle=asset_bundle)
            workbook = load_workbook(output, read_only=True)
            row = workbook["0"]
            self.assertEqual(row.cell(3, 8).value, spec_url)
            self.assertIsNone(row.cell(3, 10).value)
            self.assertIsNone(row.cell(3, 14).value)
            self.assertNotIn(spec_url, row.cell(3, 17).value)
            self.assertNotIn(sku_url, row.cell(3, 18).value)
            workbook.close()


if __name__ == "__main__":
    unittest.main()
