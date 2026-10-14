"""验证 worker 的 SKU 视觉绑定与图片 URL 分槽聚合。"""

from __future__ import annotations

import unittest
from types import SimpleNamespace
from uuid import uuid4

from app.domain.contracts import AssetRole, InputAsset, ProductDraft, SkuDraft
from app.worker.actors import (
    _apply_visual_asset_classification,
    _draft_sku_candidates,
    _generated_slot_urls,
    _matched_sku_id,
    _verified_asset_urls,
)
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


if __name__ == "__main__":
    unittest.main()
