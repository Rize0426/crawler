"""验证 worker 的 SKU 视觉绑定与图片 URL 分槽聚合。"""

from __future__ import annotations

import unittest
from types import SimpleNamespace
from uuid import uuid4

from app.domain.contracts import ProductDraft, SkuDraft
from app.worker.actors import _draft_sku_candidates, _matched_sku_id, _verified_asset_urls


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


if __name__ == "__main__":
    unittest.main()
