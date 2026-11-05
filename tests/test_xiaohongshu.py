"""Xiaohongshu package contract, settings and isolation regression tests."""

import io
import tempfile
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch
from uuid import uuid4

from fastapi import HTTPException
from openpyxl import load_workbook
from PIL import Image

from app.api import artifact_routes
from app.domain.contracts import IssueLevel, ValidationIssue
from app.export.xiaohongshu import SLOTS, XiaohongshuSettings, export_xiaohongshu, export_fingerprint, settings_for_batch, _path_component, _rows
from app.export.batch_excel import VerifiedAssetUrls
from tests.test_douyin_miaoshou import make_product, source


class XiaohongshuExportTests(unittest.TestCase):
    def test_blank_product_shared_fields_inherit_and_size_weight_are_independent(self):
        product = make_product()
        product.skus = product.skus[:1]
        product.form_data["xiaohongshu"] = {
            "brand": "", "category": " ", "freight_template": None,
            "logistics_plan": "", "return_policy": "", "size": "", "weight_grams": None,
        }
        settings = XiaohongshuSettings(size="旧批次尺码", weight_grams=9000)
        rows, issues = _rows(product, settings)
        self.assertFalse(issues)
        self.assertEqual(rows[0][3], settings.brand)
        self.assertEqual(rows[0][4], settings.category)
        self.assertEqual(rows[0][6], settings.freight_template)
        self.assertEqual(rows[0][16], settings.logistics_plan)
        self.assertEqual(rows[0][10], settings.return_policy)
        self.assertEqual(rows[0][14], "XL")
        self.assertEqual(rows[0][7], 1000)
        product.form_data["xiaohongshu"].update(size="L", weight_grams=250)
        rows, issues = _rows(product, settings)
        self.assertFalse(issues)
        self.assertEqual(rows[0][14], "L")
        self.assertEqual(rows[0][7], 250)

    def inputs(self, root, count=1):
        products, assets = [], {}
        for index in range(count):
            product = make_product()
            product.spu = source(f"SPU-{index:03d}")
            product.title = source(f"商品{index}")
            product.skus = product.skus[:1]
            product.skus[0].stock = source(0)
            images = {}
            for position, slot in enumerate(SLOTS):
                path = root / f"{index}-{slot}.png"
                Image.new("RGB", (12, 12), (position * 30, index * 20, 100)).save(path)
                images[slot] = path
            products.append(product)
            assets[str(product.id)] = images
        return products, assets

    def test_multi_product_package_workbook_and_order(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            products, assets = self.inputs(root, 2)
            products[1].form_data["xiaohongshu"] = {"category": "独立小红书类目", "size": "均码"}
            products[1].category_id = source("12345")
            report = export_xiaohongshu(products, assets, root / "out", XiaohongshuSettings())
            self.assertEqual(report["status"], "ready")
            self.assertEqual(report["ready_count"], 2)
            with zipfile.ZipFile(report["packages"][0]["path"]) as archive:
                self.assertEqual(len(archive.namelist()), 29)
                for product in products:
                    prefix = f"商品数据包/{product.spu.value}/"
                    for folder, count in (("商品图片", 2), ("电脑版商品详情图", 6), ("红", 6)):
                        names = [name for name in archive.namelist() if name.startswith(prefix + folder + "/")]
                        self.assertEqual(names, [prefix + folder + f"/{i}.jpg" for i in range(1, count + 1)])
                        for position, name in enumerate(names):
                            with Image.open(io.BytesIO(archive.read(name))) as image:
                                self.assertEqual(image.format, "JPEG")
                                self.assertAlmostEqual(image.getpixel((0, 0))[0], position * 30, delta=3)
                book = load_workbook(io.BytesIO(archive.read("商品数据包/Excel发布商品模板.xlsx")))
                sheet = book.active
                self.assertEqual(sheet.cell(3, 3).value, "奇思")
                self.assertIsNone(sheet.cell(3, 14).value)
                self.assertIsNone(sheet.cell(3, 7).value)
                self.assertIsNone(sheet.cell(3, 15).value)
                self.assertEqual(sheet.cell(4, 2).value, "商品0")
                self.assertEqual(sheet.cell(4, 12).value, 12.5)
                self.assertEqual(sheet.cell(4, 15).value, 0)
                self.assertEqual(sheet.cell(5, 4).value, "独立小红书类目")
                self.assertEqual(sheet.cell(5, 14).value, "均码")
                self.assertEqual(sheet.cell(5, 9).value, "SPU-001")
                merchant_column = next(cell.column for cell in sheet[2] if cell.value == "商家编码")
                for row in range(3, sheet.max_row + 1):
                    self.assertIsNone(sheet.cell(row, merchant_column).value)
                self.assertTrue(all(sheet.cell(row, 2).value is None for row in range(6, sheet.max_row + 1)))
                book.close()

    def test_defaults_inventory_and_explicit_size(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            products, assets = self.inputs(root)
            products[0].skus[0].stock = source(None)
            products[0].skus[0].spec_2 = source("尺码:均码")
            report = export_xiaohongshu(products, assets, root / "out", XiaohongshuSettings())
            with zipfile.ZipFile(report["packages"][0]["path"]) as archive:
                book = load_workbook(io.BytesIO(archive.read("商品数据包/Excel发布商品模板.xlsx")))
                self.assertEqual(book.active.cell(4, 14).value, "XL")
                self.assertEqual(book.active.cell(4, 15).value, 100)
                self.assertIsNone(book.active.cell(3, 15).value)
                book.close()

    def test_stock_is_per_product_and_legacy_shared_stock_is_ignored(self):
        settings = settings_for_batch(SimpleNamespace(export_settings={"xiaohongshu": {"inventory": 777}}))
        self.assertNotIn("inventory", settings.model_dump())
        self.assertNotIn("inventory", XiaohongshuSettings.model_json_schema()["properties"])
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            products, assets = self.inputs(root, 3)
            products[0].skus[0].stock = source(None)
            products[0].form_data["xiaohongshu"] = {"inventory": 888}
            products[1].skus[0].stock = source(23)
            report = export_xiaohongshu(products, assets, root / "out", settings)
            with zipfile.ZipFile(report["packages"][0]["path"]) as archive:
                book = load_workbook(io.BytesIO(archive.read("商品数据包/Excel发布商品模板.xlsx")))
                self.assertIsNone(book.active.cell(3, 15).value)
                self.assertEqual([book.active.cell(row, 15).value for row in (4, 5, 6)], [100, 23, 0])
                book.close()

    def test_issues_are_one_record_per_product_and_valid_products_survive(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            products, assets = self.inputs(root, 2)
            products[0].form_data["attributes"] = ""
            products[0].skus[0].price = source(None)
            del assets[str(products[0].id)][SLOTS[0]]
            report = export_xiaohongshu(products, assets, root / "out", XiaohongshuSettings())
            self.assertEqual(report["status"], "partial")
            self.assertEqual(len(report["issues"]), 1)
            self.assertEqual(len(report["issues"][0]["messages"]), 3)
            self.assertEqual(report["ready_count"], 1)

    def test_count_splits_whole_products(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            products, assets = self.inputs(root, 3)
            with patch("app.export.xiaohongshu.MAX_PRODUCTS", 2):
                report = export_xiaohongshu(products, assets, root / "out", XiaohongshuSettings())
            self.assertEqual([item["product_count"] for item in report["packages"]], [2, 1])

    def test_byte_limit_splits_without_losing_products(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            products, assets = self.inputs(root, 2)
            single = export_xiaohongshu(products[:1], assets, root / "single", XiaohongshuSettings())
            limit = single["packages"][0]["bytes"] + 100
            with patch("app.export.xiaohongshu.MAX_BYTES", limit):
                report = export_xiaohongshu(products, assets, root / "out", XiaohongshuSettings())
            self.assertEqual(report["ready_count"], 2)
            self.assertEqual(len(report["packages"]), 2)
            self.assertTrue(all(item["bytes"] <= limit for item in report["packages"]))

    def test_missing_public_field_is_reported_once_for_batch(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            products, assets = self.inputs(root, 2)
            report = export_xiaohongshu(products, assets, root / "out", XiaohongshuSettings(brand=""))
            self.assertEqual(report["ready_count"], 0)
            self.assertEqual(len(report["issues"]), 1)
            self.assertIsNone(report["issues"][0]["product_id"])
            self.assertEqual(report["issues"][0]["messages"], ["批次公共信息缺少品牌"])

    def test_dual_output_and_secondary_failure_isolation(self):
        from app.worker import actors
        from app.domain.contracts import ProductStatus

        for fail_secondary in (False, True):
            with self.subTest(fail_secondary=fail_secondary), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                products, assets = self.inputs(root)
                product = products[0]
                product.status = ProductStatus.COMPLETED
                record = SimpleNamespace(id=product.id, status="completed", draft=product.model_dump(mode="json"))
                batch = SimpleNamespace(id=uuid4(), template_key="douyin-miaoshou-v1", export_settings={})
                records = [SimpleNamespace(storage_path=str(path), slot=slot, origin="generated")
                           for slot, path in assets[str(product.id)].items()]
                db = MagicMock()
                db.scalars.return_value.all.side_effect = [[record], records, []]
                db.scalar.return_value = None
                original = actors._export_xiaohongshu_artifacts
                with patch.object(actors, "get_settings", return_value=SimpleNamespace(storage_root=root)), patch.object(
                    actors, "_verified_asset_urls", return_value=VerifiedAssetUrls()), patch.object(
                    actors, "_export_xiaohongshu_artifacts", side_effect=RuntimeError("secondary failure") if fail_secondary else original), patch(
                    "logging.Logger.exception",
                ):
                    actors._export_finished_batch(db, batch)
                kinds = {call.args[0].kind for call in db.add.call_args_list if hasattr(call.args[0], "kind")}
                self.assertIn("batch_full_draft", kinds)
                self.assertIn("batch_import_ready", kinds)
                if not fail_secondary:
                    self.assertIn("xiaohongshu_package_001", kinds)
                else:
                    import json

                    report = json.loads((root / "batches" / str(batch.id) / "artifacts" / "xiaohongshu" / "xiaohongshu-export.json").read_text(encoding="utf-8"))
                    self.assertEqual(report["status"], "failed")
                self.assertEqual(len(list((root / "batches" / str(batch.id) / "artifacts").glob("*.xlsx"))), 2)

    def test_settings_save_is_batch_owned_and_does_not_run_generation(self):
        batch = SimpleNamespace(id=uuid4(), template_key="douyin-miaoshou-v1", export_settings={"other": {"keep": True}})
        db = Mock()
        with patch.object(artifact_routes, "_owned_batch", return_value=batch) as owned:
            result = artifact_routes.save_xiaohongshu_export(batch.id, XiaohongshuSettings(size="均码"), db, "owner")
        owned.assert_called_once_with(db, batch.id, "owner", for_update=True)
        self.assertEqual(result.size, "均码")
        self.assertEqual(batch.export_settings["xiaohongshu"]["size"], "均码")
        self.assertEqual(batch.export_settings["other"], {"keep": True})
        db.commit.assert_called_once()

    def test_fingerprint_tracks_settings_and_image_bytes(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            products, assets = self.inputs(root)
            first = export_fingerprint(products, assets, XiaohongshuSettings())
            self.assertNotEqual(first, export_fingerprint(products, assets, XiaohongshuSettings(size="均码")))
            Image.new("RGB", (12, 12), "white").save(assets[str(products[0].id)][SLOTS[0]])
            self.assertNotEqual(first, export_fingerprint(products, assets, XiaohongshuSettings()))

    def test_subject_failure_blocks_xiaohongshu(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            products, assets = self.inputs(root)
            issue = ValidationIssue(level=IssueLevel.ERROR, code="IMAGE_SUBJECT_VALIDATION_FAILED", message="主体错误", product_id=products[0].id)
            report = export_xiaohongshu(products, assets, root / "out", XiaohongshuSettings(), extra_issues=[issue])
            self.assertEqual(report["ready_count"], 0)
            self.assertEqual(report["issues"][0]["messages"], ["主体错误"])

    def test_path_safety(self):
        for value in ("../x", "a/b", "CON", "COM1.jpg", "商品.", ""):
            self.assertFalse(_path_component(value), value)

    def test_stale_package_download_is_rejected(self):
        batch = SimpleNamespace(id=uuid4(), template_key="douyin-miaoshou-v1")
        artifact = SimpleNamespace(kind="xiaohongshu_package_001", batch_id=batch.id,
                                   filename="package.zip", storage_path="package.zip")
        db = Mock()
        db.get.return_value = artifact
        with patch.object(artifact_routes, "_owned_batch", return_value=batch), patch.object(
            artifact_routes, "_xiaohongshu_inputs", return_value=(XiaohongshuSettings(), "new")), patch.object(
            artifact_routes, "_xiaohongshu_report", return_value={"fingerprint": "old", "packages": []}):
            with self.assertRaises(HTTPException) as error:
                artifact_routes.download_artifact(uuid4(), db, "owner")
            self.assertEqual(error.exception.status_code, 409)

    def test_blockers_aggregate_platform_messages_per_product(self):
        identifier = uuid4()
        batch = SimpleNamespace(id=uuid4(), template_key="douyin-miaoshou-v1")
        issues = [SimpleNamespace(product_id=identifier, message=message, code="MISSING", sku="SKU", field="title", excel_row=4)
                  for message in ("缺少标题", "缺少图片", "缺少图片")]
        db = Mock()
        db.scalars.return_value.all.return_value = issues
        with patch.object(artifact_routes, "_owned_batch", return_value=batch), patch.object(
            artifact_routes, "_xiaohongshu_inputs", return_value=(XiaohongshuSettings(), "hash")), patch.object(
            artifact_routes, "_xiaohongshu_report", return_value={"fingerprint": "hash", "issues": [
                {"product_id": str(identifier), "messages": ["缺少颜色", "缺少颜色"]}]}):
            rows = artifact_routes.list_batch_blockers(batch.id, db, "owner")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["issue_count"], 3)
        self.assertIn("小红书：缺少颜色", rows[0]["message"])

