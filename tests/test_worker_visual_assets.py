"""验证 worker 的 SKU 视觉绑定与图片 URL 分槽聚合。"""

from __future__ import annotations

import unittest
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4

from PIL import Image

from app.domain.contracts import AssetRole, InputAsset, ProductDraft, SkuDraft
from app.worker.actors import (
    _apply_visual_asset_classification,
    _claim_recovery_tick,
    _draft_sku_candidates,
    _generated_slot_urls,
    _matched_sku_id,
    _save_product,
    _verified_asset_urls,
    parse_import,
)
from app.worker import actors
from app.api.service import product_from_record


class WorkerVisualAssetTests(unittest.TestCase):
    """覆盖 SKU 标签唯一匹配和通用图片排除规则。"""

    @staticmethod
    def _draft(*codes: str) -> ProductDraft:
        skus = [SkuDraft() for _ in codes]
        for sku, code in zip(skus, codes, strict=True):
            sku.sku.value = code
        return ProductDraft(skus=skus)

    def test_sku_binding_requires_one_label_or_one_candidate(self) -> None:
        draft = self._draft("SKU-A", "SKU-B")

        self.assertEqual(_draft_sku_candidates(draft), ["SKU-A", "SKU-B"])
        self.assertEqual(_matched_sku_id(draft, ["SKU-A"]), draft.skus[0].id)
        self.assertIsNone(_matched_sku_id(draft, ["SKU-A", "SKU-B"]))
        self.assertIsNone(_matched_sku_id(draft, []))

        single = self._draft("SKU-ONLY")
        self.assertEqual(_matched_sku_id(single, []), single.skus[0].id)

    def test_variant_images_are_excluded_from_common_image_lists(self) -> None:
        sku_id = uuid4()

        def record(
            role: str, url: str | None, *, verified: bool = True,
            linked_sku_id=None, requirements: list[str] | None = None,
        ) -> SimpleNamespace:
            return SimpleNamespace(
                role=role, public_url=url, public_verified=verified,
                sku_id=linked_sku_id,
                processing_requirements=requirements or [],
            )

        assets = _verified_asset_urls([
            record("main", "https://cdn.example/main.jpg", requirements=["white_background"]),
            record("detail", "https://cdn.example/detail.jpg"),
            record("sku", "https://cdn.example/sku.jpg", linked_sku_id=sku_id),
            record("spec_1_image", "https://cdn.example/spec-1.jpg", linked_sku_id=sku_id),
            record(
                "spec_2_image", "https://cdn.example/spec-2.jpg",
                verified=False, linked_sku_id=sku_id,
            ),
            record("spec_3_image", "https://cdn.example/unbound-spec.jpg"),
            record("style_reference", "https://cdn.example/style.jpg"),
        ])

        self.assertEqual(
            assets.carousel,
            ("https://cdn.example/main.jpg", "https://cdn.example/detail.jpg"),
        )
        self.assertEqual(assets.details, assets.carousel)
        self.assertEqual(assets.sku_by_id, {str(sku_id): "https://cdn.example/sku.jpg"})
        self.assertEqual(
            assets.spec_images_by_sku,
            {str(sku_id): {1: "https://cdn.example/spec-1.jpg"}},
        )
        self.assertEqual(assets.spec_requested_by_sku, {str(sku_id): {1, 2}})
        self.assertTrue(assets.verified)

    def test_main_role_precedes_earlier_white_detail(self) -> None:
        white_requirement = ["white_background"]
        detail_url = "https://cdn.example/position-0-detail.jpg"
        main_url = "https://cdn.example/position-1-main.jpg"
        records = [
            SimpleNamespace(
                role="detail", public_url=detail_url, public_verified=True,
                sku_id=None, processing_requirements=white_requirement,
            ),
            SimpleNamespace(
                role="main", public_url=main_url, public_verified=True,
                sku_id=None, processing_requirements=[],
            ),
        ]

        assets = _verified_asset_urls(records)

        self.assertEqual(assets.main, main_url)
        self.assertEqual(assets.carousel, (main_url, detail_url))
        self.assertEqual(assets.details, (main_url, detail_url))

    def test_main_is_empty_when_main_role_is_missing(self) -> None:
        first_url = "https://cdn.example/position-0-detail.jpg"
        white_url = "https://cdn.example/position-1-white-detail.jpg"
        records = [
            SimpleNamespace(
                role="detail", public_url=first_url, public_verified=True,
                sku_id=None, processing_requirements=[],
            ),
            SimpleNamespace(
                role="detail", public_url=white_url, public_verified=True,
                sku_id=None, processing_requirements=["white_background"],
            ),
        ]

        assets = _verified_asset_urls(records)

        self.assertEqual(assets.main, "")
        self.assertEqual(assets.carousel, (first_url, white_url))
        self.assertEqual(assets.details, (first_url, white_url))

    def test_duplicate_size_images_keep_spec_role_for_manual_review(self) -> None:
        draft = self._draft("SKU-A")
        draft.assets = [
            InputAsset(
                path=f"size-{index}.jpg", filename=f"size-{index}.jpg",
                mime_type="image/jpeg", width=800, height=800,
                sha256=str(index) * 64, position=index,
            )
            for index in (1, 2)
        ]

        _apply_visual_asset_classification(draft, [
            {"role": "spec_1_image", "sku_labels": ["SKU-A"]},
            {"role": "spec_1_image", "sku_labels": ["SKU-A"]},
        ], ["SKU-A"])

        self.assertEqual(
            [asset.role for asset in draft.assets],
            [AssetRole.SPEC_1_IMAGE, AssetRole.SPEC_1_IMAGE],
        )
        self.assertEqual(draft.assets[0].sku_id, draft.skus[0].id)
        self.assertIsNone(draft.assets[1].sku_id)
        ProductDraft.model_validate(draft.model_dump(mode="json"))

        records = [
            SimpleNamespace(
                role=asset.role.value,
                public_url=f"https://cdn.example/{asset.filename}",
                public_verified=True,
                sku_id=asset.sku_id,
                processing_requirements=[],
            )
            for asset in draft.assets
        ]
        urls = _verified_asset_urls(records)

        self.assertEqual(urls.carousel, ())
        self.assertEqual(urls.details, ())
        self.assertEqual(
            urls.spec_images_by_sku,
            {str(draft.skus[0].id): {1: "https://cdn.example/size-1.jpg"}},
        )

    def test_generated_slot_identity_prefers_database_metadata(self) -> None:
        records = [
            SimpleNamespace(
                id=uuid4(), position=0, origin="generated", slot="00_product_main_plain",
                storage_path="C:/renamed/result.jpg", public_verified=True,
                public_url="https://cdn.example/plain.jpg",
            ),
            SimpleNamespace(
                id=uuid4(), position=1, origin="upload", slot=None,
                storage_path="C:/legacy/images/01_lifestyle_atmosphere.jpg", public_verified=True,
                public_url="https://cdn.example/lifestyle.jpg",
            ),
            SimpleNamespace(
                id=uuid4(), position=2, origin="upload", slot=None,
                storage_path="C:/uploads/00_product_main_text.jpg", public_verified=True,
                public_url="https://cdn.example/not-generated.jpg",
            ),
            SimpleNamespace(
                id=uuid4(), position=3, origin="generated", slot="00_product_main_plain",
                storage_path="C:/renamed/retry.jpg", public_verified=True,
                public_url="https://cdn.example/plain-retry.jpg",
            ),
        ]

        self.assertEqual(_generated_slot_urls(records), {
            "00_product_main_plain": "https://cdn.example/plain-retry.jpg",
            "01_lifestyle_atmosphere": "https://cdn.example/lifestyle.jpg",
        })

    def test_upload_results_distinguish_input_and_generated_assets_sharing_path(self) -> None:
        for generated_first in (False, True):
            for generated_ok in (False, True):
                with self.subTest(generated_first=generated_first, generated_ok=generated_ok):
                    draft = ProductDraft()
                    product = SimpleNamespace(id=draft.id, draft=draft.model_dump(mode="json"))
                    main = SimpleNamespace(
                        storage_path="prepared/white-main.jpg", role="main",
                        origin="product_processing", slot=None,
                        public_url=None, public_verified=False,
                    )
                    plain = SimpleNamespace(
                        storage_path=main.storage_path, role="generated_main_plain",
                        origin="generated", slot="00_product_main_plain",
                        public_url=None, public_verified=False,
                    )
                    records = [plain, main] if generated_first else [main, plain]
                    db = Mock()
                    db.scalars.return_value.all.return_value = records
                    actors._apply_stage_data(db, product, "upload_assets", {"assets": {
                        "input_assets": [{
                            "local_path": main.storage_path, "role": "main",
                            "ok": True, "public_reachable": True,
                            "public_url": "https://cdn.example/input-main.jpg",
                        }],
                        "details": [{
                            "local_path": plain.storage_path, "slot": plain.slot,
                            "ok": generated_ok, "public_reachable": generated_ok,
                            "public_url": "https://cdn.example/plain.jpg" if generated_ok else None,
                        }],
                    }})
                    self.assertEqual(main.public_url, "https://cdn.example/input-main.jpg")
                    self.assertTrue(main.public_verified)
                    self.assertEqual(plain.public_verified, generated_ok)
                    self.assertEqual(
                        _generated_slot_urls(records),
                        {"00_product_main_plain": "https://cdn.example/plain.jpg"} if generated_ok else {},
                    )

    def test_product_response_restores_persisted_generated_identity(self) -> None:
        asset = InputAsset(
            path="result.jpg", filename="result.jpg", mime_type="image/jpeg",
            width=480, height=480, sha256="a" * 64,
        )
        draft = ProductDraft(assets=[asset])
        record = SimpleNamespace(
            draft=draft.model_dump(mode="json"),
            assets=[SimpleNamespace(
                id=asset.id, origin="generated", slot="00_product_main_plain",
                public_url=None, public_verified=False,
            )],
        )

        restored = product_from_record(record)

        self.assertEqual(restored.assets[0].origin, "generated")
        self.assertEqual(restored.assets[0].slot, "00_product_main_plain")

    def test_recovery_tick_uses_one_redis_claim_per_time_bucket(self) -> None:
        client = Mock()
        client.set.side_effect = [True, False]
        now = datetime(2026, 10, 14, 8, 0, 7, tzinfo=timezone.utc)

        with patch("redis.Redis.from_url", return_value=client):
            self.assertTrue(_claim_recovery_tick(now))
            self.assertFalse(_claim_recovery_tick(now))

        first_key = client.set.call_args_list[0].args[0]
        second_key = client.set.call_args_list[1].args[0]
        self.assertEqual(first_key, second_key)
        self.assertEqual(client.set.call_args_list[0].kwargs, {"nx": True, "ex": 60})

    def test_parse_import_ignores_non_pending_duplicate_message(self) -> None:
        record = SimpleNamespace(status="parsing")
        database = Mock()
        database.__enter__ = Mock(return_value=database)
        database.__exit__ = Mock(return_value=None)
        database.get.return_value = record

        with patch.object(actors, "SessionLocal", return_value=database), patch.object(
            actors, "import_content_sha256",
        ) as content_hash:
            parse_import.fn(str(uuid4()))

        content_hash.assert_not_called()

    def test_import_only_enables_main_detail_classification_for_miaoshou(self) -> None:
        for template_key, expected_roles in (
            ("douyin-miaoshou-v1", [AssetRole.MAIN, AssetRole.DETAIL]),
            ("amazon-us-v1", [AssetRole.MAIN, AssetRole.SPEC_1_IMAGE]),
        ):
            with self.subTest(template=template_key), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                draft = ProductDraft()
                draft.title.value = "商品标题"
                draft.form_data["attributes"] = "设计灵感：\n- 壁画纹样\n功能：\n- 首饰收纳"
                attributes = draft.form_data["attributes"]
                for index, name in enumerate(("商品主图.png", "尺寸图.png")):
                    path = root / name
                    Image.new("RGB", (32, 32), "white").save(path)
                    draft.assets.append(InputAsset(
                        path=str(path), filename=name, mime_type="image/png",
                        width=32, height=32, sha256=str(index) * 64, position=index,
                    ))
                record = SimpleNamespace(
                    id=uuid4(), batch_id=uuid4(), status="pending", storage_path=str(root),
                    original_name="product", created_at=datetime.now(timezone.utc), summary={},
                )
                database = Mock()
                database.__enter__ = Mock(return_value=database)
                database.__exit__ = Mock(return_value=None)
                database.bind = None
                database.get.side_effect = [record, SimpleNamespace(template_key=template_key)]
                database.scalar.return_value = record
                database.scalars.return_value.all.return_value = []
                with patch.object(actors, "SessionLocal", return_value=database), patch.object(
                    actors, "import_content_sha256", return_value="a" * 64,
                ), patch.object(actors, "load_dotenv", return_value={}), patch.object(
                    actors, "import_loose_files", return_value=draft,
                ), patch.object(actors, "adapt_listing_for_template", return_value=(draft, {})), patch.object(
                    actors, "_save_product", return_value=SimpleNamespace(id=draft.id),
                ), patch.object(actors, "analyze_product_images", wraps=actors.analyze_product_images) as analyze:
                    parse_import.fn(str(record.id))
                self.assertEqual(record.status, "completed", getattr(record, "error_message", None))
                self.assertEqual(analyze.call_args.kwargs["main_detail_only"], template_key == "douyin-miaoshou-v1")
                self.assertEqual([asset.role for asset in draft.assets], expected_roles)
                self.assertEqual(draft.form_data["attributes"], attributes)

    def test_import_restores_upload_names_for_main_filename_rule(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name in ("source-001.png", "source-003.png"):
                Image.new("RGB", (32, 32), "white").save(root / name)
            (root / "source-002.txt").write_text("商品标题：测试商品", encoding="utf-8")
            record = SimpleNamespace(
                id=uuid4(), batch_id=uuid4(), status="pending", storage_path=str(root),
                original_name="product", created_at=datetime.now(timezone.utc),
                summary={"filenames": ["细节.png", "商品.txt", "九色鹿主图.png"]},
            )
            database = Mock()
            database.__enter__ = Mock(return_value=database)
            database.__exit__ = Mock(return_value=None)
            database.bind = None
            database.get.side_effect = [record, SimpleNamespace(template_key="douyin-miaoshou-v1")]
            database.scalar.return_value = record
            database.scalars.return_value.all.return_value = []
            with patch.object(actors, "SessionLocal", return_value=database), patch.object(
                actors, "load_dotenv", return_value={},
            ), patch.object(actors, "adapt_listing_for_template", side_effect=lambda draft, *_args, **_kwargs: (draft, {})), patch.object(
                actors, "_save_product", return_value=SimpleNamespace(id=uuid4()),
            ) as save, patch("app.importers.vision.http_json") as request:
                parse_import.fn(str(record.id))
            self.assertEqual(record.status, "completed", getattr(record, "error_message", None))
            request.assert_not_called()
            self.assertEqual(record.summary["vision"]["provider"], "filename_rules")
            saved_draft = save.call_args.args[2]
            self.assertEqual([asset.role for asset in saved_draft.assets], [AssetRole.DETAIL, AssetRole.MAIN])

    def test_import_defers_text_completion_and_only_falls_back_when_vision_unavailable(self) -> None:
        for provider, expected_calls in (("aihub", 0), ("local_rules", 1)):
            with self.subTest(provider=provider), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                image = root / "product.png"
                Image.new("RGB", (32, 32), "white").save(image)
                (root / "product.txt").write_text(
                    "商品标题：测试商品\nThe item weighs 250 grams.", encoding="utf-8",
                )
                draft = ProductDraft()
                draft.title.value = "测试商品"
                draft.assets = [InputAsset(
                    path=str(image), filename=image.name, mime_type="image/png",
                    width=32, height=32, sha256="a" * 64, position=0,
                )]
                record = SimpleNamespace(
                    id=uuid4(), batch_id=uuid4(), status="pending", storage_path=str(root),
                    original_name="product", created_at=datetime.now(timezone.utc), summary={},
                )
                database = Mock()
                database.__enter__ = Mock(return_value=database)
                database.__exit__ = Mock(return_value=None)
                database.bind = None
                database.get.side_effect = [record, SimpleNamespace(template_key="amazon-us-v1")]
                database.scalar.return_value = record
                database.scalars.return_value.all.return_value = []
                with (
                    patch.object(actors, "SessionLocal", return_value=database),
                    patch.object(actors, "load_dotenv", return_value={
                        "AIHUB_BASE_URL": "https://model.invalid/v1",
                        "AIHUB_API_KEY": "test", "AIHUB_TEXT_MODEL": "test-model",
                    }),
                    patch.object(actors, "import_content_sha256", return_value="b" * 64),
                    patch.object(actors, "import_loose_files", return_value=draft),
                    patch.object(actors, "analyze_product_images", return_value={
                        "available": provider != "local_rules", "provider": provider,
                        "form_data": {}, "images": [], "requires_review": False,
                    }),
                    patch.object(actors, "adapt_listing_for_template", return_value=(draft, {})),
                    patch.object(actors, "_save_product", return_value=SimpleNamespace(id=draft.id)),
                    patch("app.importers.service.http_json", return_value={
                        "choices": [{"message": {"content": '{"weight": 0.25}'}}],
                    }) as request,
                ):
                    parse_import.fn(str(record.id))
                self.assertEqual(record.status, "completed", getattr(record, "error_message", None))
                self.assertEqual(request.call_count, expected_calls)
                if expected_calls:
                    self.assertEqual(draft.weight.value, 0.25)

    def test_parse_import_exits_when_content_lock_is_held(self) -> None:
        record = SimpleNamespace(
            status="pending", storage_path="unused.zip", batch_id=uuid4(), kind="zip",
        )
        database = Mock()
        database.__enter__ = Mock(return_value=database)
        database.__exit__ = Mock(return_value=None)
        database.get.return_value = record
        engine = Mock()
        engine.dialect = SimpleNamespace(name="postgresql")
        connection = Mock()
        connection.scalar.return_value = False
        engine.connect.return_value = connection
        database.bind = engine

        with patch.object(actors, "SessionLocal", return_value=database), patch.object(
            actors, "import_content_sha256", return_value="a" * 64,
        ):
            parse_import.fn(str(uuid4()))

        connection.scalar.assert_called_once()
        connection.commit.assert_called_once()
        connection.close.assert_called_once()
        database.refresh.assert_not_called()

    def test_parse_import_rechecks_status_after_acquiring_lock(self) -> None:
        import_id = uuid4()
        record = SimpleNamespace(
            id=import_id, status="pending", storage_path="unused.zip", batch_id=uuid4(), kind="zip",
        )
        database = Mock()
        database.__enter__ = Mock(return_value=database)
        database.__exit__ = Mock(return_value=None)
        database.get.return_value = record
        def locked_record(_statement):
            record.status = "parsing"
            return record

        database.scalar.side_effect = locked_record
        engine = Mock()
        engine.dialect = SimpleNamespace(name="postgresql")
        connection = Mock()
        connection.scalar.return_value = True
        engine.connect.return_value = connection
        database.bind = engine

        with patch.object(actors, "SessionLocal", return_value=database), patch.object(
            actors, "import_content_sha256", return_value="b" * 64,
        ):
            parse_import.fn(str(import_id))

        database.scalar.assert_called_once()
        self.assertIsNotNone(database.scalar.call_args.args[0]._for_update_arg)
        database.refresh.assert_not_called()
        connection.execute.assert_called_once()
        self.assertEqual(connection.commit.call_count, 2)
        connection.close.assert_called_once()

    def test_save_product_reuses_existing_import_content(self) -> None:
        batch_id = uuid4()
        existing = SimpleNamespace(id=uuid4())
        database = Mock()
        database.scalar.return_value = existing

        with patch("app.api.service.sync_product_children") as sync_children:
            result = _save_product(
                database, batch_id, ProductDraft(), input_hash="c" * 64,
            )

        self.assertIs(result, existing)
        database.add.assert_not_called()
        database.flush.assert_not_called()
        sync_children.assert_not_called()

    def test_save_product_records_import_content_hash(self) -> None:
        database = Mock()
        database.scalar.return_value = None
        input_hash = "d" * 64

        with patch("app.api.service.sync_product_children"):
            product = _save_product(
                database, uuid4(), ProductDraft(), input_hash=input_hash,
            )

        self.assertEqual(product.input_hash, input_hash)
        database.add.assert_called_once_with(product)


if __name__ == "__main__":
    unittest.main()
