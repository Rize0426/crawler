from decimal import Decimal
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch
from uuid import uuid4

from fastapi import HTTPException
from fastapi.testclient import TestClient

from app.api.main import app
from app.api import product_routes
from app.api.schemas import ProductPatch
from app.domain.contracts import ProductDraft, SkuDraft
from app.domain.pricing import adjust_price, calculate_product_pricing
from app.export.batch_excel import VerifiedAssetUrls, miaoshou_product_rows


def processing_draft():
    return ProductDraft(
        product_length={"value": 74}, product_width={"value": 65}, product_height={"value": 75},
        form_data={"product_processing_profile": "miaoshou-v1"},
        skus=[SkuDraft(), SkuDraft()],
    )


class ProductPricingTests(TestCase):
    def test_manual_price_mode_survives_save_and_reload_for_all_templates(self):
        for template in ("amazon-us-v1", "douyin-miaoshou-v1", "miaoshou-crossborder-v1"):
            with self.subTest(template=template):
                stored = processing_draft()
                stored.form_data["publication_template"] = template
                record = SimpleNamespace(
                    id=stored.id, batch_id=uuid4(), version=1, draft=stored.model_dump(mode="json"),
                )
                payload = stored.model_dump(mode="json")
                payload["form_data"]["price_mode"] = "custom"
                payload["skus"][0]["price"] = {"value": 45.5, "source": "manual", "confirmed": True}
                payload["skus"][1]["price"]["value"] = 12.99
                payload["product_width"]["value"] = 100
                with patch.object(product_routes, "_editable_product", return_value=record), patch.object(
                    product_routes, "_owned_batch", return_value=SimpleNamespace(template_key=template),
                ), patch.object(product_routes, "sync_product_children"):
                    saved = product_routes.patch_product(
                        stored.id, ProductPatch(version=1, draft=ProductDraft.model_validate(payload)), Mock(), "test",
                    )
                restored = ProductDraft.model_validate(saved.model_dump(mode="json"))
                self.assertEqual(restored.form_data["price_mode"], "custom")
                self.assertEqual([sku.price.value for sku in restored.skus], [45.5, 12.99])
                self.assertNotIn("pricing", restored.form_data)

    def test_custom_processing_prices_survive_reload_dimension_edits_and_export(self):
        draft = processing_draft()
        draft.form_data["price_mode"] = "custom"
        draft.skus[0].price.value = 25.5
        draft.skus[1].price.value = 29
        draft.product_width.value = None
        restored = ProductDraft.model_validate(draft.model_dump(mode="json"))
        rows, _ = miaoshou_product_rows(restored, VerifiedAssetUrls(), first_excel_row=2)
        self.assertEqual([row["price"] for row in rows], [25.5, 29])
        self.assertNotIn("pricing", restored.form_data)

    def test_explicit_formula_can_be_enabled_for_amazon_then_disabled(self):
        draft = ProductDraft(
            form_data={"publication_template": "amazon-us-v1", "price_mode": "formula",
                       "pricing_settings": {"mode": "overseas", "currency": "USD"}},
            product_length={"value": 74}, product_width={"value": 65}, product_height={"value": 75},
        )
        expected = calculate_product_pricing((74, 65, 75), {"mode": "overseas", "currency": "USD"})
        self.assertEqual(draft.skus[0].price.value, float(expected.final_price))
        draft.form_data["price_mode"] = "custom"
        draft.skus[0].price.value = 55
        draft.refresh_processing_price()
        self.assertEqual(draft.skus[0].price.value, 55)
        self.assertNotIn("pricing", draft.form_data)

    def test_crossborder_import_does_not_replace_supplied_prices(self):
        draft = ProductDraft(form_data={"publication_template": "miaoshou-crossborder-v1"},
                             skus=[SkuDraft(price={"value": 28}), SkuDraft(price={"value": 32})])
        self.assertEqual([sku.price.value for sku in draft.skus], [28, 32])
        self.assertNotIn("pricing", draft.form_data)

    def test_sample_preserves_cost_precision(self):
        pricing = calculate_product_pricing((74, 65, 75))
        self.assertEqual(Decimal(pricing.volume_cm3), Decimal("360.75"))
        self.assertEqual(Decimal(pricing.production_cost), Decimal("2.0613255"))
        self.assertEqual(Decimal(pricing.raw_price), Decimal("12.883284375"))
        self.assertEqual(pricing.production_cost_display, "2.06")
        self.assertEqual(pricing.rounded_price, "12.88")
        self.assertEqual(pricing.final_price, "12.99")
        self.assertEqual(pricing.actual_margin, "84.13")

    def test_tail_threshold_rounds_half_up_before_comparison(self):
        for raw, expected in (
            ("12.00", "11.99"), ("12.19", "11.99"), ("12.20", "11.99"),
            ("12.21", "12.99"), ("12.50", "12.99"), ("12.99", "12.99"),
            ("13.00", "12.99"), ("13.20", "12.99"), ("13.21", "13.99"),
            ("12.204999", "11.99"), ("12.205", "12.99"), ("12.995", "12.99"),
            ("0", ".99"), ("0.20", ".99"), ("0.995", ".99"),
        ):
            with self.subTest(raw=raw):
                self.assertEqual(adjust_price(Decimal(raw)), Decimal(expected))

    def test_geometry_validation_and_overflow(self):
        for dimensions in (
            (0, 1, 1), (-1, 1, 1), (float("nan"), 1, 1),
            (float("inf"), 1, 1), (1e308, 1e308, 1e308),
            (None, -1, 1), (True, 1, 1), (1, 2), (1, 2, 3, 4),
        ):
            with self.subTest(dimensions=dimensions), self.assertRaises(ValueError):
                calculate_product_pricing(dimensions)
        self.assertIsNone(calculate_product_pricing((74, None, 75)))
        self.assertEqual(calculate_product_pricing((1e-300, 1e-300, 1e-300)).final_price, "0.99")
        self.assertEqual(calculate_product_pricing((1, 1, 1)).final_price, "0.99")

    def test_snapshot_replaces_old_prices_and_ignores_client_breakdown(self):
        snapshot = processing_draft().model_dump(mode="json")
        snapshot["skus"][0]["price"]["value"] = 15.99
        snapshot["form_data"]["pricing"] = {"final_price": "999.99"}
        restored = ProductDraft.model_validate(snapshot)
        self.assertEqual([sku.price.value for sku in restored.skus], [12.99, 12.99])
        self.assertEqual(restored.form_data["pricing"]["final_price"], "12.99")

    def test_save_uses_server_dimensions_and_preserves_processing_marker(self):
        stored = processing_draft()
        record = SimpleNamespace(id=stored.id, batch_id=uuid4(), version=1, draft=stored.model_dump(mode="json"))
        draft = stored.model_copy(deep=True)
        draft.form_data.clear()
        draft.product_length.value = 100
        draft.product_width.value = 50
        draft.product_height.value = 50
        draft.skus[0].price.value = 999
        db = Mock()
        with patch.object(product_routes, "_editable_product", return_value=record), patch.object(
            product_routes, "sync_product_children",
        ):
            saved = product_routes.patch_product(stored.id, ProductPatch(version=1, draft=draft), db, "test")
        self.assertEqual([sku.price.value for sku in saved.skus], [8.99, 8.99])
        self.assertEqual(record.draft["form_data"]["pricing"]["final_price"], "8.99")
        self.assertEqual(record.draft["skus"][0]["price"]["value"], 8.99)
        db.commit.assert_called_once()

    def test_incomplete_dimensions_clear_prices_and_block_export(self):
        draft = processing_draft()
        draft.product_width.value = None
        rows, issues = miaoshou_product_rows(draft, VerifiedAssetUrls(), first_excel_row=2)
        self.assertTrue(all(row["price"] is None for row in rows))
        self.assertTrue(any(issue.field == "price" for issue in issues))
        self.assertNotIn("pricing", draft.form_data)

    def test_export_recalculates_stale_price_after_dimension_edit(self):
        draft = processing_draft()
        draft.product_length.value = 100
        draft.product_width.value = 50
        draft.product_height.value = 50
        draft.skus[0].price.value = 999
        rows, _ = miaoshou_product_rows(draft, VerifiedAssetUrls(), first_excel_row=2)
        self.assertEqual([row["price"] for row in rows], [8.99, 8.99])

    def test_ordinary_import_preserves_manual_price(self):
        draft = ProductDraft()
        draft.skus[0].price.value = 21.5
        restored = ProductDraft.model_validate(draft.model_dump(mode="json"))
        rows, _ = miaoshou_product_rows(restored, VerifiedAssetUrls(), first_excel_row=2)
        self.assertEqual(rows[0]["price"], 21.5)
        self.assertNotIn("pricing", restored.form_data)

    def test_preview_uses_same_rules_and_rejects_bad_requests(self):
        client = TestClient(app)
        response = client.post("/api/v1/product-pricing", json={"dimensions_mm": [74, 65, 75]}, headers={"x-user-id": "test"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), calculate_product_pricing((74, 65, 75)).model_dump())
        for dimensions in ([0, 65, 75], [None, 65, 75], [True, 65, 75], ["NaN", 65, 75], [1e308] * 3, [74, 65]):
            with self.subTest(dimensions=dimensions):
                response = client.post("/api/v1/product-pricing", json={"dimensions_mm": dimensions}, headers={"x-user-id": "test"})
                self.assertEqual(response.status_code, 422)

    def test_save_rejects_invalid_dimensions_even_if_marker_removed(self):
        stored = processing_draft()
        record = SimpleNamespace(id=stored.id, batch_id=stored.batch_id, draft=stored.model_dump(mode="json"))
        draft = stored.model_copy(deep=True)
        draft.form_data.clear()
        draft.product_length.value = 0
        with patch.object(product_routes, "_editable_product", return_value=record), self.assertRaises(HTTPException) as raised:
            product_routes.patch_product(stored.id, ProductPatch(version=1, draft=draft), Mock(), "test")
        self.assertEqual(raised.exception.status_code, 422)
