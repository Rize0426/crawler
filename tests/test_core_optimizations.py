"""覆盖三项核心优化的最小回归测试：TXT、规格2和图片聚合。"""

from __future__ import annotations

import json
import tempfile
import unittest
import zipfile
from pathlib import Path

from app.assets.oss import aggregate_uploaded_images
from app.domain.contracts import ProductDraft
from app.importers.service import import_archive, import_json, import_loose_files, merge_txt_context


class CoreOptimizationTests(unittest.TestCase):
    """验证不依赖外部 API 的确定性业务规则。"""

    def test_multiple_txt_files_are_merged_and_aliases_are_parsed(self) -> None:
        """多个 TXT 均参与解析，别名字段和尺寸数值被正确清洗。"""

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            first = root / "01-base.txt"
            second = root / "02-size.txt"
            first.write_text("SPU：SPU-001\n平台类目 ID: 123\n品牌 ID：0\n重量: 1.25kg\n", encoding="utf-8")
            second.write_text("商品尺寸: 100x50x20 mm\n尺码模板 ID: 88\n", encoding="utf-8")
            context = merge_txt_context([second, first])
            draft = import_loose_files([second, first])
        self.assertIn("01-base.txt", context)
        self.assertIn("02-size.txt", context)
        self.assertEqual(draft.listing.raw_text, context)
        self.assertEqual(draft.spu.value, "SPU-001")
        self.assertEqual(draft.category_id.value, "123")
        self.assertEqual(draft.brand_id.value, "0")
        self.assertEqual(draft.product_length.value, 100)
        self.assertEqual(draft.product_width.value, 50)
        self.assertEqual(draft.product_height.value, 20)
        self.assertEqual(draft.size_template_id.value, "88")

    def test_archive_preserves_dimensions_from_every_source_txt(self) -> None:
        """归档中先后两份 TXT 都留完整导入审计，不被最后一份文本覆盖。"""

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            archive = root / "product.zip"
            with zipfile.ZipFile(archive, "w") as package:
                package.writestr("01-dimensions.txt", "Length: approximately 125 mm\nWidth: 80 mm\n")
                package.writestr("02-listing.txt", "Title: Generic Product\nMax height: 40 mm\n")
            draft = import_archive(archive, root / "extracted")

        self.assertIn("===== 01-dimensions.txt =====", draft.listing.raw_text)
        self.assertIn("===== 02-listing.txt =====", draft.listing.raw_text)
        self.assertIn("Length: approximately 125 mm", draft.listing.raw_text)
        self.assertIn("Max height: 40 mm", draft.listing.raw_text)

    def test_spec_2_is_optional_in_draft_shape(self) -> None:
        """默认 SKU 的规格2为空不会触发领域模型错误。"""

        draft = ProductDraft()
        self.assertIsNone(draft.skus[0].spec_2.value)

    def test_structured_skus_default_color_name_and_migrate_legacy_value(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "skus.json"
            path.write_text(json.dumps({"skus": [
                {"sku": "SKU-1", "spec_1": "焦糖棕"},
                {"sku": "SKU-2", "sku_spec_name": "奶油白", "spec_1": "奶油白"},
            ]}, ensure_ascii=False), encoding="utf-8")
            draft = import_json(path)

        self.assertEqual([sku.sku_spec_name.value for sku in draft.skus], ["颜色", "颜色"])
        self.assertEqual([sku.spec_1.value for sku in draft.skus], ["焦糖棕", "奶油白"])
        self.assertFalse(draft.skus[0].sku_spec_name.warnings)
        self.assertTrue(draft.skus[1].sku_spec_name.warnings)

    def test_uploaded_images_are_deduplicated_and_main_is_first(self) -> None:
        """明确标记的主图优先；重复 URL 只保留一份。"""

        inputs = [
            {"ok": True, "role": "detail", "public_url": "https://cdn/detail.jpg"},
            {"ok": True, "role": "main", "public_url": "https://cdn/main.jpg"},
        ]
        generated = [
            {"ok": True, "role": "detail", "public_url": "https://cdn/detail.jpg"},
            {"ok": True, "role": "detail", "public_url": "https://cdn/generated.jpg"},
        ]
        result = aggregate_uploaded_images(inputs, generated)
        self.assertEqual(result["detail_images"], result["banner_images"])
        self.assertEqual(result["detail_images"][0], "https://cdn/main.jpg")
        self.assertEqual(len(result["detail_images"]), 3)

    def test_white_detail_does_not_override_later_non_white_main(self) -> None:
        """白底属性不参与排序，较后的非白底主图仍必须排在首位。"""

        result = aggregate_uploaded_images(
            [
                {
                    "ok": True, "role": "detail", "white_background": True,
                    "public_url": "https://cdn/white-detail.jpg",
                },
                {"ok": True, "role": "main", "public_url": "https://cdn/main.jpg"},
            ],
            [],
        )
        self.assertEqual(result["main"], "https://cdn/main.jpg")
        self.assertEqual(result["detail_images"][0], "https://cdn/main.jpg")
        self.assertEqual(result["banner_images"][0], "https://cdn/main.jpg")

    def test_main_is_empty_when_main_role_is_missing(self) -> None:
        """没有明确主图时保持主图为空，不用普通详情图静默顶替。"""

        result = aggregate_uploaded_images(
            [
                {"ok": False, "role": "detail", "public_url": "https://cdn/failed.jpg"},
                {"ok": True, "role": "detail", "public_url": "https://cdn/first.jpg"},
                {
                    "ok": True, "role": "detail", "white_background": True,
                    "public_url": "https://cdn/second-white.jpg",
                },
            ],
            [],
        )
        self.assertEqual(result["main"], "")
        self.assertEqual(result["detail_images"][0], "https://cdn/first.jpg")


if __name__ == "__main__":
    unittest.main()
