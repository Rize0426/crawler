"""抖音妙手 v1 的字段、图片槽位和模板指纹回归。"""

from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4

from fastapi import HTTPException
from openpyxl import load_workbook
from PIL import Image

from app.api.service import sync_product_children
from app.api.validation import validate_product
from app.api import routes as api_routes
from app.api import artifact_routes as artifact_api
from app.api import import_routes as import_api
from app.api.batch_routes import list_platform_templates
from app.domain.contracts import AssetRole, FieldSource, InputAsset, ProductDraft, SkuDraft, SourceField
from app.export.batch_excel import VerifiedAssetUrls, export_batch, miaoshou_product_rows
from app.export.copy_adapter import adapt_listing_for_template
from app.export.templates import get_platform_template
from app.generation.profiles import image_profile
from app.importers.service import apply_vision_form_data, complete_missing_fields, import_txt
from app.importers.vision import _form_data_from_text
from app.pipeline.context import context_from_product
from app.pipeline.stages import export_product
from app.product_processing import image_asset
from app.worker import actors
from app.worker.actors import _import_summary_required_fields, _stages_for_template


ROOT = Path(__file__).resolve().parents[1]


def source(value):
    return SourceField(value=value, source=FieldSource.MANUAL, confirmed=True)


def workbook_rows(path):
    workbook = load_workbook(path, read_only=True)
    try:
        return list(workbook.active.iter_rows(values_only=True))
    finally:
        workbook.close()


def make_product() -> ProductDraft:
    product = ProductDraft(
        spu=source("SPU-DY-001"), title=source("中文妙手商品标题"),
        assets=[InputAsset(
            role=AssetRole.MAIN, path="main.jpg", filename="main.jpg", mime_type="image/jpeg",
            width=480, height=480, sha256="a" * 64,
        )],
        skus=[
            SkuDraft(sku=source("SKU-001"), spec_1=source("颜色:红"), price=source(12.5), stock=source(10)),
            SkuDraft(sku=source("SKU-002"), spec_1=source("颜色:蓝"), price=source(13.5), stock=source(8)),
        ],
    )
    product.form_data = {"selling_points": ["便携耐用", "细节清晰"]}
    return product


class DouyinMiaoshouTests(unittest.TestCase):
    MIAOSHOU_TEXT = """商品ID：SPU-199
商品标题：3D打印风车小屋拼装模型 / 创意桌面建筑摆件
SKU规格名称：白色
规格1：白色
SKU编码：SKU-199
SKU价格：14.99
SKU库存：100

商品属性：
产品特色：四瓣风车造型，侧边手摇手柄，可联动风叶旋转。
适用场景：办公桌、书桌、床头柜、展示架。
适用人群/用途：送朋友、儿童节礼物、桌面治愈减压摆件。
"""

    def test_template_api_exposes_miaoshou_form_contract(self) -> None:
        templates = list_platform_templates("owner")
        template = next(item for item in templates if item.key == "douyin-miaoshou-v1")
        self.assertEqual(template.form_profile, "miaoshou-v1")
        self.assertEqual(template.title_label, "中文商品标题")
        self.assertEqual(template.title_min_length, 1)
        self.assertFalse(template.spec_required)
        self.assertEqual(template.image_profile, "zh-cn-six-v2")
        self.assertEqual(template.export_profile, "miaoshou-v1")
        amazon = next(item for item in templates if item.key == "amazon-us-v1")
        self.assertEqual(amazon.image_profile, "amazon-detail-four-v1")
        self.assertEqual(amazon.export_profile, "amazon-us")

    def test_image_counts_follow_template_instead_of_language(self) -> None:
        for language in ("en", "zh-CN"):
            with self.subTest(language=language):
                profile = image_profile("amazon-us-v1", language)
                self.assertEqual(profile.expected_count, 4)
                self.assertTrue(all(item.kind == "detail" for item in profile.slots))
        self.assertEqual(image_profile("douyin-miaoshou-v1", "zh-CN").expected_count, 6)
        with self.assertRaisesRegex(ValueError, "MIAOSHOU_IMAGE_LANGUAGE"):
            image_profile("douyin-miaoshou-v1", "en")

    def test_unknown_templates_do_not_fall_back_to_amazon(self) -> None:
        with self.assertRaisesRegex(ValueError, "UNSUPPORTED_IMAGE_PROFILE"):
            image_profile("unknown", "zh-CN")
        with self.assertRaisesRegex(ValueError, "UNSUPPORTED_PLATFORM_TEMPLATE"):
            _stages_for_template("unknown")
        template = get_platform_template("amazon-us-v1")
        with tempfile.TemporaryDirectory() as directory, self.assertRaisesRegex(ValueError, "UNSUPPORTED_PLATFORM_TEMPLATE"):
            export_batch("unknown", [], {}, Path(directory), template.template_path, template.mapping_path, template_key="unknown")

    def test_import_summary_uses_miaoshou_required_fields(self) -> None:
        required = _import_summary_required_fields(make_product(), "douyin-miaoshou-v1")
        self.assertEqual(
            list(required),
            ["商品ID", "中文商品标题", "SKU编码", "SKU价格", "SKU库存"],
        )
        self.assertNotIn("类目 ID", required)
        self.assertNotIn("品牌 ID", required)

    def test_miaoshou_txt_is_filled_locally_without_light_model(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "白色小屋字段.txt"
            path.write_bytes(self.MIAOSHOU_TEXT.encode("gb18030"))
            draft = import_txt(path)
            with patch("app.importers.service.http_json") as request:
                draft, audit = complete_missing_fields(
                    draft, self.MIAOSHOU_TEXT,
                    {
                        "AIHUB_BASE_URL": "https://text.example/v1",
                        "AIHUB_API_KEY": "secret",
                        "AIHUB_LIGHT_TEXT_MODEL": "light-model",
                    },
                    source_file=path.name,
                    form_profile="miaoshou-v1",
                )

        self.assertEqual(draft.spu.value, "SPU-199")
        self.assertEqual(draft.title.value, "3D打印风车小屋拼装模型 / 创意桌面建筑摆件")
        self.assertEqual(draft.skus[0].sku_spec_name.value, "颜色")
        self.assertEqual(draft.skus[0].spec_1.value, "白色")
        self.assertIn("请核对规格1", draft.skus[0].sku_spec_name.warnings[0])
        self.assertEqual(draft.skus[0].sku.value, "SKU-199")
        self.assertEqual(draft.skus[0].price.value, 14.99)
        self.assertEqual(draft.skus[0].stock.value, 100)
        self.assertEqual(
            draft.form_data["attributes"],
            "产品特色：四瓣风车造型，侧边手摇手柄，可联动风叶旋转。\n"
            "适用场景：办公桌、书桌、床头柜、展示架。\n"
            "适用人群/用途：送朋友、儿童节礼物、桌面治愈减压摆件。",
        )
        self.assertTrue(audit["ok"])
        self.assertFalse(audit["called"])
        self.assertEqual(audit["requested_fields"], [])
        request.assert_not_called()

    def test_miaoshou_visual_text_fallback_recognizes_template_labels(self) -> None:
        values = _form_data_from_text(self.MIAOSHOU_TEXT)
        self.assertEqual(values["product_name"], "3D打印风车小屋拼装模型 / 创意桌面建筑摆件")
        self.assertEqual(values["specifications"], "白色")
        self.assertEqual(values["sku"], "SKU-199")
        self.assertEqual(values["price"], "14.99")
        self.assertEqual(values["inventory"], "100")
        self.assertIn("适用场景：办公桌、书桌、床头柜、展示架。", values["attributes"])

    def test_visual_form_data_does_not_override_local_miaoshou_values(self) -> None:
        draft = make_product()
        draft.form_data = {"title_zh": "TXT 标题", "attributes": "TXT 商品属性"}
        apply_vision_form_data(draft, {
            "title_zh": "视觉标题",
            "attributes": "视觉商品属性",
            "material": "视觉补充材质",
        })
        self.assertEqual(draft.form_data["title_zh"], "TXT 标题")
        self.assertEqual(draft.form_data["attributes"], "TXT 商品属性")
        self.assertEqual(draft.form_data["material"], "视觉补充材质")

    def test_old_import_summary_is_normalized_for_miaoshou(self) -> None:
        summary = import_api._template_import_summary({
            "detected_fields": ["商品标题"],
            "missing_fields": ["spu", "类目 ID", "重量", "品牌 ID", "SKU", "价格", "库存"],
        }, "douyin-miaoshou-v1")
        self.assertEqual(summary["detected_fields"], ["中文商品标题"])
        self.assertEqual(summary["missing_fields"], ["商品ID", "SKU编码", "SKU价格", "SKU库存"])

    def test_template_resource_and_six_slot_contract(self) -> None:
        template = get_platform_template("douyin-miaoshou-v1")
        self.assertTrue(template.template_path.is_file())
        mapping = json.loads(template.mapping_path.read_text(encoding="utf-8"))
        self.assertEqual(hashlib.sha256(template.template_path.read_bytes()).hexdigest(), mapping["template_sha256"])
        profile = image_profile(template.key, template.copy_language)
        self.assertEqual(profile.expected_count, 6)
        self.assertEqual(profile.slots[0].slot, "00_product_main_text")
        self.assertEqual(profile.slots[-1].slot, "04_dimensions_specs")

    def test_chinese_adapter_and_validation_do_not_require_amazon_fields(self) -> None:
        product = make_product()
        product.title = SourceField()
        product.listing.english_title = SourceField()
        product.form_data["title_zh"] = "人工确认中文标题"
        adapted, audit = adapt_listing_for_template(product, "douyin-miaoshou-v1")
        self.assertEqual(adapted.title.value, "人工确认中文标题")
        self.assertTrue(audit["ok"])
        self.assertFalse(validate_product(adapted, "douyin-miaoshou-v1"))

    def test_miaoshou_requires_exactly_one_valid_main_image(self) -> None:
        product = make_product()
        product.assets[0].valid = False
        self.assertIn("MAIN_IMAGE_REQUIRED", {
            issue.code for issue in validate_product(product, "douyin-miaoshou-v1")
        })
        product.assets[0].valid = True
        duplicate = product.assets[0].model_copy(deep=True)
        duplicate.id = uuid4()
        product.assets.append(duplicate)
        self.assertIn("MULTIPLE_MAIN_IMAGES", {
            issue.code for issue in validate_product(product, "douyin-miaoshou-v1")
        })

    def test_miaoshou_export_does_not_use_generated_listing_title(self) -> None:
        product = make_product()
        product.title = SourceField(
            value="Unconfirmed Amazon source title", source=FieldSource.STRUCTURED_FILE,
            confirmed=False,
        )
        product.form_data["title_zh"] = "中文来源标题"
        adapted, _ = adapt_listing_for_template(product, "douyin-miaoshou-v1")
        self.assertEqual(adapted.title.value, "中文来源标题")

        adapted.title = SourceField(
            value="Unconfirmed Amazon source title", source=FieldSource.STRUCTURED_FILE,
            confirmed=False,
        )
        adapted.listing.english_title = source("不应导出的模型文案标题")
        generated = {item.slot: f"https://cdn.example/{item.slot}.jpg" for item in image_profile(
            "douyin-miaoshou-v1", "zh-CN",
        ).slots}
        template = get_platform_template("douyin-miaoshou-v1")
        with tempfile.TemporaryDirectory() as directory:
            report = export_batch(
                "batch-title", [adapted],
                {str(adapted.id): VerifiedAssetUrls(generated_by_slot=generated, verified=True)},
                Path(directory), template.template_path, template.mapping_path,
                template_key=template.key,
            )
            rows = workbook_rows(report["artifacts"]["full"])
            self.assertEqual(rows[2][1], "中文来源标题")

    def test_export_uses_generated_template_url_for_k_and_p_first_item(self) -> None:
        product = make_product()
        profile = image_profile("douyin-miaoshou-v1", "zh-CN")
        generated = {item.slot: f"https://cdn.example/{item.slot}.jpg" for item in profile.slots}
        assets = {str(product.id): VerifiedAssetUrls(generated_by_slot=generated, verified=True)}
        template = get_platform_template("douyin-miaoshou-v1")
        with tempfile.TemporaryDirectory() as directory:
            report = export_batch(
                "batch-1", [product], assets, Path(directory), template.template_path,
                template.mapping_path, template_key=template.key,
            )
            self.assertEqual(report["import_ready_row_count"], 2)
            self.assertIn("ready", report["artifacts"])
            self.assertNotIn("csv", report["artifacts"])
            self.assertEqual(Path(report["artifacts"]["full"]).name, "妙手批量导入.xlsx")
            self.assertEqual(Path(report["artifacts"]["ready"]).name, "妙手批量导入_仅通过校验.xlsx")
            self.assertEqual(workbook_rows(report["artifacts"]["ready"]), workbook_rows(report["artifacts"]["full"]))
            rows = workbook_rows(report["artifacts"]["full"])
            self.assertEqual(len(rows[1]), 17)
            self.assertEqual(rows[1][0:3], ("商品ID", "商品标题", "SKU规格名称"))
            self.assertEqual(len(rows), 4)
            for row in rows[2:]:
                main = row[10]
                details = row[15].split(",")
                self.assertEqual(main, generated["00_product_main_text"])
                self.assertEqual(main, details[0])
                self.assertEqual(details, [generated[item.slot] for item in profile.slots])
                self.assertEqual(len(details), 6)
            self.assertEqual(rows[2][2], "颜色")
            self.assertEqual(rows[2][3], "红")
            self.assertEqual(rows[3][2], "颜色")
            self.assertEqual(rows[3][3], "蓝")
            self.assertIsNone(rows[2][11])
            self.assertEqual(rows[2][7:9], (12.5, 10))

    def test_retried_oss_urls_replace_same_slots_and_keep_xlsx_order(self) -> None:
        profile = image_profile("douyin-miaoshou-v1", "zh-CN")
        slots = [item.slot for item in profile.slots]
        template = get_platform_template("douyin-miaoshou-v1")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            product = make_product()
            original = root / "white-main.jpg"
            Image.new("RGB", (480, 480), "white").save(original)
            product.assets = [image_asset(original, AssetRole.MAIN)]
            for position, slot in enumerate(slots, 1):
                path = root / f"{slot}.jpg"
                Image.new("RGB", (480, 480), "white").save(path)
                asset = image_asset(path, actors._generated_role(slot), position)
                asset.origin, asset.slot = "generated", slot
                product.assets.append(asset)
            record = SimpleNamespace(
                id=product.id, draft=product.model_dump(mode="json"), assets=[], skus=[],
            )
            db = Mock()
            sync_product_children(db, record, product)
            for asset in record.assets:
                asset.public_verified = True
                asset.public_url = f"https://cdn.example/old/{asset.slot or 'prepared'}.jpg"
            identities = {asset.slot: (asset.id, asset.position) for asset in record.assets}
            expected = {slot: f"https://cdn.example/old/{slot}.jpg" for slot in slots}
            # Retry/upload order differs from presentation/export order.
            for slot in ("00_product_main_plain", "00_product_main_text", "02_detail_closeup"):
                retry = root / f"{slot}.retry-2.jpg"
                Image.new("RGB", (480, 480), "silver").save(retry)
                actors._apply_stage_data(db, record, "generate_images", {
                    "images": [{"ok": True, "slot": slot, "output": str(retry)}],
                })
                changed = next(asset for asset in record.assets if asset.slot == slot)
                self.assertFalse(changed.public_verified)
                self.assertIsNone(changed.public_url)
                url = f"https://cdn.example/new/{slot}.retry-2.jpg"
                db.scalars.return_value.all.return_value = record.assets
                actors._apply_stage_data(db, record, "upload_assets", {"assets": {
                    "details": [{
                        "slot": slot, "local_path": str(retry), "ok": True,
                        "public_reachable": True, "public_url": url,
                    }],
                }})
                expected[slot] = url
                self.assertEqual({asset.slot: (asset.id, asset.position) for asset in record.assets}, identities)
            # Export gathers current verified DB slots, independent of filenames and upload order.
            urls = actors._verified_asset_urls(list(reversed(record.assets)))
            self.assertEqual(urls.generated_by_slot, expected)
            report = export_batch(
                "retry-batch", [ProductDraft.model_validate(record.draft)],
                {str(product.id): urls}, root / "export", template.template_path,
                template.mapping_path, template_key=template.key,
            )
            self.assertEqual(report["import_ready_row_count"], len(product.skus))
            for kind in ("full", "ready"):
                for row in workbook_rows(report["artifacts"][kind])[2:]:
                    self.assertEqual(row[10], expected["00_product_main_text"])
                    self.assertEqual(row[11:15], (None, None, None, None))
                    self.assertEqual(row[15].split(","), [expected[slot] for slot in slots])

    def test_export_does_not_copy_attribute_name_into_spec_value(self) -> None:
        product = make_product()
        product.skus[0].sku_spec_name = source("颜色")
        product.skus[0].spec_1 = SourceField()
        product.skus[1].sku_spec_name = SourceField()
        product.skus[1].spec_1 = source("蓝色")
        profile = image_profile("douyin-miaoshou-v1", "zh-CN")
        generated = {item.slot: f"https://cdn.example/{item.slot}.jpg" for item in profile.slots}
        template = get_platform_template("douyin-miaoshou-v1")
        with tempfile.TemporaryDirectory() as directory:
            report = export_batch(
                "batch-spec-fallback", [product],
                {str(product.id): VerifiedAssetUrls(generated_by_slot=generated, verified=True)},
                Path(directory), template.template_path, template.mapping_path,
                template_key=template.key,
            )
            rows = workbook_rows(report["artifacts"]["full"])

        self.assertEqual(rows[2][2:4], ("颜色", None))
        self.assertEqual(rows[3][2:4], ("颜色", "蓝色"))

    def test_export_never_falls_back_to_plain_when_template_main_is_missing(self) -> None:
        generated = {item.slot: f"https://cdn.example/{item.slot}.jpg" for item in image_profile(
            "douyin-miaoshou-v1", "zh-CN",
        ).slots if item.slot != "00_product_main_text"}
        rows, issues = miaoshou_product_rows(
            make_product(), VerifiedAssetUrls(generated_by_slot=generated, verified=True), first_excel_row=3,
        )
        self.assertTrue(issues)
        self.assertTrue(all(not row["main_image_1"] for row in rows))

    def test_explicit_empty_attributes_do_not_fall_back_to_selling_points(self) -> None:
        product = make_product()
        product.form_data["attributes"] = ""
        profile = image_profile("douyin-miaoshou-v1", "zh-CN")
        generated = {item.slot: f"https://cdn.example/{item.slot}.jpg" for item in profile.slots}
        template = get_platform_template("douyin-miaoshou-v1")
        with tempfile.TemporaryDirectory() as directory:
            report = export_batch(
                "batch-empty-attributes", [product],
                {str(product.id): VerifiedAssetUrls(generated_by_slot=generated, verified=True)},
                Path(directory), template.template_path, template.mapping_path,
                template_key=template.key,
            )
            rows = workbook_rows(report["artifacts"]["full"])
            self.assertIsNone(rows[2][16])

    def test_miaoshou_skips_copy_generation_stage(self) -> None:
        miaoshou_stages = [name for name, _status in _stages_for_template("douyin-miaoshou-v1")]
        amazon_stages = [name for name, _status in _stages_for_template("amazon-us-v1")]
        self.assertNotIn("generate_copy", miaoshou_stages)
        self.assertIn("generate_copy", amazon_stages)
        self.assertEqual(miaoshou_stages[-1], "export_product")

    def test_miaoshou_rejects_copy_downloads(self) -> None:
        batch_id = uuid4()
        product_id = uuid4()
        artifact_id = uuid4()
        batch = SimpleNamespace(id=batch_id, template_key="douyin-miaoshou-v1")
        product = SimpleNamespace(id=product_id, batch_id=batch_id)
        artifact = SimpleNamespace(
            id=artifact_id, batch_id=batch_id, kind="optimized_copy",
            storage_path="legacy.txt", mime_type="text/plain", filename="优化文案.txt",
        )

        class Db:
            def get(self, model, identifier):
                if model is api_routes.ProductRecord and identifier == product_id:
                    return product
                if model is api_routes.ArtifactRecord and identifier == artifact_id:
                    return artifact
                return None

        with patch.object(artifact_api, "_owned_batch", return_value=batch):
            for action in (
                lambda: artifact_api.download_optimized_copy(product_id, Db(), "owner"),
                lambda: artifact_api.download_artifact(artifact_id, Db(), "owner"),
                lambda: artifact_api.preview_artifact(artifact_id, Db(), "owner"),
            ):
                with self.subTest(action=action), self.assertRaises(HTTPException) as raised:
                    action()
                self.assertEqual(raised.exception.status_code, 404)

    def test_result_downloads_and_previews_use_the_templates_xlsx(self) -> None:
        for template_key, filename in (
            ("douyin-miaoshou-v1", "妙手批量导入.xlsx"),
            ("amazon-us-v1", "批量导入结果.xlsx"),
        ):
            with self.subTest(template=template_key), tempfile.TemporaryDirectory() as directory:
                template = get_platform_template(template_key)
                report = export_batch("batch", [], {}, Path(directory), template.template_path, template.mapping_path, template_key=template_key)
                batch_id = uuid4()
                batch = SimpleNamespace(id=batch_id, template_key=template_key)
                artifact = SimpleNamespace(
                    id=uuid4(), batch_id=batch_id, product_id=None, kind="batch_full_draft",
                    filename=filename, storage_path=report["artifacts"]["full"],
                    mime_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                )

                class Db:
                    def get(self, _model, _identifier):
                        return artifact

                    def scalar(self, _statement):
                        return artifact

                    def scalars(self, _statement):
                        return SimpleNamespace(all=lambda: [artifact])

                with patch.object(artifact_api, "_owned_batch", return_value=batch), patch.object(
                    artifact_api, "get_settings", return_value=SimpleNamespace(storage_root=Path(directory)),
                ):
                    response = artifact_api.download_batch_result(batch_id, Db(), "owner")
                    self.assertEqual(response.filename, filename)
                    self.assertEqual(Path(response.path).suffix, ".xlsx")
                    self.assertEqual(artifact_api.list_artifacts(batch_id, Db(), "owner")[0]["filename"], filename)
                    preview = artifact_api.preview_artifact(artifact.id, Db(), "owner")
                    self.assertEqual(preview["type"], "table")
                    if template_key == "douyin-miaoshou-v1":
                        self.assertEqual(preview["sheet"], "示例1模板")
                        self.assertEqual(len(preview["rows"][1]), 17)
                        artifact.filename = "妙手批量导入.csv"
                        artifact.storage_path = str(Path(directory) / artifact.filename)
                        self.assertEqual(artifact_api.list_artifacts(batch_id, Db(), "owner"), [])
                        for action in (
                            lambda: artifact_api.download_batch_result(batch_id, Db(), "owner"),
                            lambda: artifact_api.download_artifact(artifact.id, Db(), "owner"),
                            lambda: artifact_api.preview_artifact(artifact.id, Db(), "owner"),
                        ):
                            with self.assertRaises(HTTPException) as raised:
                                action()
                            self.assertEqual(raised.exception.status_code, 404)

    def test_generated_image_api_separates_products_and_preserves_historical_four(self) -> None:
        batch_id = uuid4()
        historical_id = uuid4()
        current_id = uuid4()
        products = [SimpleNamespace(id=historical_id), SimpleNamespace(id=current_id)]
        detail_slots = [item.slot for item in image_profile("douyin-miaoshou-v1", "zh-CN").slots[2:]]

        def asset(product_id, slot, position, *, generated, identifier=None):
            return SimpleNamespace(
                id=identifier or uuid4(), product_id=product_id, position=position,
                role="detail", origin="generated" if generated else "upload", slot=slot if generated else None,
                storage_path=f"C:/storage/images/{slot}.jpg", public_verified=False, public_url=None,
                sha256="a" * 64,
            )

        historical = [asset(historical_id, slot, index, generated=False) for index, slot in enumerate(detail_slots)]
        current = [asset(current_id, slot, index, generated=True) for index, slot in enumerate(detail_slots)]
        replaced_id = uuid4()
        current.append(asset(current_id, detail_slots[0], 99, generated=True, identifier=replaced_id))
        records = historical + current

        class Db:
            def scalar(self, _statement):
                return SimpleNamespace(
                    id=batch_id, owner_id="owner", template_key="douyin-miaoshou-v1",
                    image_text_language="zh-CN",
                )

            def scalars(self, statement):
                entity = statement.column_descriptions[0]["entity"]
                values = records if entity is api_routes.AssetRecord else products
                return SimpleNamespace(all=lambda: values)

        with tempfile.TemporaryDirectory() as directory, patch.object(
            artifact_api, "get_settings", return_value=SimpleNamespace(storage_root=Path(directory)),
        ):
            payload = artifact_api.list_generated_images(batch_id, Db(), "owner")

        by_product = {str(item["product_id"]): item for item in payload["products"]}
        old_result = by_product[str(historical_id)]
        new_result = by_product[str(current_id)]
        self.assertEqual(old_result["expected_count"], 4)
        self.assertEqual(old_result["strategy_version"], "legacy-four-v1")
        self.assertEqual(new_result["expected_count"], 6)
        self.assertEqual(len(new_result["images"]), 4)
        self.assertEqual(
            next(item["id"] for item in new_result["images"] if item["slot"] == detail_slots[0]),
            replaced_id,
        )
        self.assertTrue(all(item["product_id"] == historical_id for item in old_result["images"]))
        self.assertTrue(all(item["product_id"] == current_id for item in new_result["images"]))
        preview = next(item for item in new_result["images"] if item["id"] == replaced_id)
        self.assertEqual(preview["preview_url"], f"/api/v1/assets/{replaced_id}/preview?v={'a' * 64}")
        self.assertIn(f"download=true&v={'a' * 64}", preview["download_url"])

        current[-1].sha256 = "b" * 64
        with tempfile.TemporaryDirectory() as directory, patch.object(
            api_routes, "get_settings", return_value=SimpleNamespace(storage_root=Path(directory)),
        ):
            refreshed = artifact_api.list_generated_images(batch_id, Db(), "owner")
        updated = next(
            image for product in refreshed["products"] for image in product["images"] if image["id"] == replaced_id
        )
        self.assertNotEqual(updated["preview_url"], preview["preview_url"])
        self.assertEqual(updated["id"], preview["id"])

    def test_amazon_historical_six_images_keep_manifest_slots(self) -> None:
        batch_id, product_id = uuid4(), uuid4()
        batch = SimpleNamespace(id=batch_id, owner_id="owner", template_key="amazon-us-v1", image_text_language="zh-CN")
        historical = image_profile("douyin-miaoshou-v1", "zh-CN")

        class Db:
            def scalars(self, statement):
                entity = statement.column_descriptions[0]["entity"]
                values = [] if entity is api_routes.AssetRecord else [SimpleNamespace(id=product_id)]
                return SimpleNamespace(all=lambda: values)

        with tempfile.TemporaryDirectory() as directory:
            manifest = Path(directory) / "batches" / str(batch_id) / "pipeline" / "products" / str(product_id) / "manifests" / "generate_images.json"
            manifest.parent.mkdir(parents=True)
            manifest.write_text(json.dumps({"data": {
                "image_strategy": historical.version, "slots": [item.slot for item in historical.slots],
            }}), encoding="utf-8")
            with patch.object(artifact_api, "_owned_batch", return_value=batch), patch.object(
                artifact_api, "get_settings", return_value=SimpleNamespace(storage_root=Path(directory)),
            ):
                result = artifact_api.list_generated_images(batch_id, Db(), "owner")["products"][0]
            self.assertEqual(result["expected_count"], 6)
            self.assertEqual([item["slot"] for item in result["slots"]], [item.slot for item in historical.slots])
            self.assertEqual([item["order"] for item in result["slots"]], list(range(1, 7)))
            self.assertEqual(result["strategy_version"], historical.version)

    def test_pipeline_upload_inputs_exclude_generated_assets(self) -> None:
        product = make_product()
        product.assets.append(InputAsset(
            role=AssetRole.GENERATED_MAIN_PLAIN, origin="generated", slot="00_product_main_plain",
            path="generated.jpg", filename="generated.jpg", mime_type="image/jpeg",
            width=480, height=480, sha256="b" * 64, position=1,
        ))
        with tempfile.TemporaryDirectory() as directory:
            context = context_from_product(
                product, Path(directory), image_text_language="zh-CN",
                template_key="douyin-miaoshou-v1",
            )
            self.assertEqual([item.path.name for item in context.input_assets], ["main.jpg"])
            self.assertIsNotNone(context.product_draft_path)
            restored = ProductDraft.model_validate_json(context.product_draft_path.read_text(encoding="utf-8"))
            self.assertEqual(restored.assets[-1].slot, "00_product_main_plain")

    def test_single_product_stage_exports_miaoshou_columns(self) -> None:
        product = make_product()
        with tempfile.TemporaryDirectory() as directory:
            output_dir = Path(directory)
            context = context_from_product(
                product, output_dir, image_text_language="zh-CN",
                template_key="douyin-miaoshou-v1",
            )
            profile = image_profile("douyin-miaoshou-v1", "zh-CN")
            (output_dir / "oss_assets.json").write_text(json.dumps({
                "public_access_complete": True,
                "all_input_assets": [],
                "details": [{
                    "slot": item.slot, "ok": True, "public_reachable": True,
                    "public_url": f"https://cdn.example/{item.slot}.jpg",
                } for item in profile.slots],
            }), encoding="utf-8")

            result = export_product(context)

            self.assertEqual(result.status.value, "succeeded")
            self.assertEqual(Path(result.data["path"]).suffix, ".xlsx")
            rows = workbook_rows(result.data["path"])
            self.assertEqual(rows[2][0], "SPU-DY-001")
            self.assertEqual(rows[2][10], rows[2][15].split(",")[0])
            self.assertEqual(len(rows[2][15].split(",")), 6)


if __name__ == "__main__":
    unittest.main()
