from dataclasses import replace

import pytest
from openpyxl import load_workbook
from PIL import Image

from app.api.validation import validate_product
from app.domain.contracts import AssetRole, InputAsset, ProductDraft, SkuDraft
from app.export.batch_excel import (
    VerifiedAssetUrls, crossborder_product_rows, export_batch, miaoshou_product_rows, product_rows,
)
from app.export.templates import TEMPLATES
from app.generation.profiles import image_profile


KEYS = list(TEMPLATES)
BUILDERS = {
    "amazon-us-v1": product_rows,
    "douyin-miaoshou-v1": miaoshou_product_rows,
    "miaoshou-crossborder-v1": crossborder_product_rows,
}


def draft_for(key):
    return ProductDraft(
        title={"value": "A Simple Desktop Storage Display Figure"},
        main_image_subtitle={"value": "Desktop Display"},
        spu={"value": "SPU-1"}, category_id={"value": "1"}, brand_id={"value": "1"},
        weight={"value": 1}, product_length={"value": 10},
        product_width={"value": 20}, product_height={"value": 30},
        form_data={"price_mode": "custom", "publication_template": key},
        skus=[{"sku": {"value": "SKU-1"}, "spec_1": {"value": "color:Black"},
               "price": {"value": 12.99}, "stock": {"value": 100}}],
    )


@pytest.fixture
def verified(tmp_path):
    paths, urls = {}, {}
    for spec in image_profile("miaoshou-crossborder-v1", "en").slots:
        path = tmp_path / f"{spec.slot}.jpg"
        Image.new("RGB", (1024, 1024), "white").save(path)
        paths[spec.slot] = str(path)
        urls[spec.slot] = f"https://cdn.example/{spec.slot}.jpg"
    return VerifiedAssetUrls(
        main=next(iter(urls.values())), carousel=tuple(urls.values()), details=tuple(urls.values()),
        generated_by_slot=urls, generated_paths_by_slot=paths, verified=True,
    )


@pytest.mark.parametrize("key", KEYS)
@pytest.mark.parametrize("value", [-1, float("nan"), float("inf"), float("-inf"), True])
def test_invalid_prices_are_blocked_by_form_and_export(key, value, verified, tmp_path):
    draft = draft_for(key)
    draft.skus[0].price.value = value
    assert any(issue.code == "PRICE_FORMAT" for issue in validate_product(draft, key))
    template = TEMPLATES[key]
    report = export_batch("bad-price", [draft], {str(draft.id): verified}, tmp_path,
                          template.template_path, template.mapping_path, template_key=key)
    assert report["import_ready_row_count"] == 0
    assert any(issue["code"] == "PRICE_FORMAT" and issue["field"] == "skus.0.price"
               and issue["excel_row"] for issue in report["issues"])


@pytest.mark.parametrize("key", KEYS)
@pytest.mark.parametrize("value", [None, 0, 12.99])
def test_missing_and_valid_prices_keep_existing_rules(key, value, verified):
    draft = draft_for(key)
    draft.skus[0].price.value = value
    api_issues = [issue for issue in validate_product(draft, key) if issue.field == "skus.0.price"]
    _, export_issues = BUILDERS[key](draft, verified, first_excel_row=10)
    if value is None:
        assert any(issue.code == "REQUIRED_FIELD" for issue in api_issues)
        assert any(issue.code == "EXPORT_REQUIRED_FIELD" and issue.field == "price" for issue in export_issues)
    else:
        assert not api_issues
        assert not export_issues


@pytest.mark.parametrize("key", KEYS)
@pytest.mark.parametrize("value", [-1, 1.5, float("nan"), float("inf"), True])
def test_invalid_stock_is_reported_without_numeric_conversion_errors(key, value, verified):
    draft = draft_for(key)
    draft.skus[0].stock.value = value
    assert any(issue.code == "STOCK_FORMAT" for issue in validate_product(draft, key))
    _, issues = BUILDERS[key](draft, verified, first_excel_row=10)
    assert any(issue.code == "STOCK_FORMAT" for issue in issues)


@pytest.mark.parametrize("key", KEYS)
def test_normalized_duplicate_combinations_block_both_form_and_ready_export(key, verified, tmp_path):
    draft = draft_for(key)
    draft.skus.append(draft.skus[0].model_copy(deep=True))
    draft.skus[1].sku.value = "SKU-2"
    draft.skus[0].spec_1.value = "Color : Black   Satin"
    draft.skus[1].spec_1.value = "color: black satin " if key == "amazon-us-v1" else " black satin "
    draft.skus[0].spec_2.value = "size:L" if key == "amazon-us-v1" else "尺寸：L"
    draft.skus[1].spec_2.value = "size: l" if key == "amazon-us-v1" else " l "
    # Use an English key for crossborder's independent copy screening.
    if key == "miaoshou-crossborder-v1":
        draft.skus[0].spec_2.value = "size:L"
    duplicates = [issue for issue in validate_product(draft, key) if issue.code == "DUPLICATE_SKU_COMBINATION"]
    assert {issue.field for issue in duplicates} == {"skus.0.spec_1", "skus.1.spec_1"}
    template = TEMPLATES[key]
    report = export_batch("duplicate", [draft], {str(draft.id): verified}, tmp_path,
                          template.template_path, template.mapping_path, template_key=key)
    assert report["import_ready_row_count"] == 0
    assert report["sku_count"] == 2
    assert any(issue["code"] == "DUPLICATE_SKU_COMBINATION" for issue in report["issues"])
    draft.skus[1].spec_2.value = "size:XL" if key == "amazon-us-v1" else "XL"
    assert not any(issue.code == "DUPLICATE_SKU_COMBINATION" for issue in validate_product(draft, key))
    assert not any(issue.code == "DUPLICATE_SKU_COMBINATION"
                   for issue in BUILDERS[key](draft, verified, first_excel_row=10)[1])


@pytest.mark.parametrize("key", KEYS)
def test_blank_combinations_are_not_inferred_as_duplicate_variants(key):
    draft = draft_for(key)
    draft.skus[0].spec_1.value = " \t "
    draft.skus.append(draft.skus[0].model_copy(deep=True))
    draft.skus[1].sku.value = "SKU-2"
    assert not any(issue.code == "DUPLICATE_SKU_COMBINATION" for issue in validate_product(draft, key))


@pytest.mark.parametrize("key", KEYS)
def test_sku_image_requires_correct_link_before_running_for_every_template(key):
    draft = draft_for(key)
    draft.skus[0].upload_sku_image = True
    assert any(issue.code == "SKU_IMAGE_REQUIRED" for issue in validate_product(draft, key))
    asset = InputAsset(role=AssetRole.SKU, filename="sku.jpg", path="sku.jpg",
                       mime_type="image/jpeg", width=100, height=100, sha256="a" * 64)
    draft.assets = [asset]
    assert any(issue.code == "IMAGE_SKU_REQUIRED" for issue in validate_product(draft, key))
    draft.assets[0].sku_id = draft.skus[0].id
    assert not any(issue.code in {"SKU_IMAGE_REQUIRED", "IMAGE_SKU_REQUIRED", "IMAGE_SKU_NOT_FOUND"}
                   for issue in validate_product(draft, key))


@pytest.mark.parametrize("key", KEYS)
@pytest.mark.parametrize("url", ["", "http://cdn.example/sku.jpg", "https://cdn.example/sku.jpg"])
def test_selected_sku_images_need_verified_https_for_every_export(key, url, verified):
    draft = draft_for(key)
    sku = draft.skus[0]
    sku.upload_sku_image = True
    bundle = replace(verified, sku_by_id={str(sku.id): url})
    rows, issues = BUILDERS[key](draft, bundle, first_excel_row=10)
    assert rows[0]["sku_image"] == url
    assert any(issue.code == "SKU_IMAGE_UPLOAD_FAILED" for issue in issues) == (not url.startswith("https://"))
    _, unverified_issues = BUILDERS[key](draft, replace(bundle, verified=False), first_excel_row=10)
    assert any(issue.code == "SKU_IMAGE_UPLOAD_FAILED" for issue in unverified_issues)
    sku.upload_sku_image = False
    rows, issues = BUILDERS[key](draft, bundle, first_excel_row=10)
    assert rows[0]["sku_image"] == ""
    assert not any(issue.code == "SKU_IMAGE_UPLOAD_FAILED" for issue in issues)


def test_crossborder_s_column_maps_sku_images_without_cross_talk_or_global_fallback(verified, tmp_path):
    key = "miaoshou-crossborder-v1"
    draft = draft_for(key)
    draft.skus.extend([
        SkuDraft(sku={"value": "SKU-2"}, spec_1={"value": "White"}, price={"value": 10}, stock={"value": 1}),
        SkuDraft(sku={"value": "SKU-3"}, spec_1={"value": "Blue"}, price={"value": 10}, stock={"value": 1}),
    ])
    draft.skus[0].upload_sku_image = draft.skus[1].upload_sku_image = True
    urls = {str(sku.id): f"https://cdn.example/{index}.jpg" for index, sku in enumerate(draft.skus)}
    bundle = replace(verified, sku_by_id=urls, sku="https://cdn.example/global.jpg")
    template = TEMPLATES[key]
    report = export_batch("sku-images", [draft], {str(draft.id): bundle}, tmp_path,
                          template.template_path, template.mapping_path, template_key=key)
    assert report["import_ready_row_count"] == 3
    wb = load_workbook(report["artifacts"]["ready"])
    try:
        assert [wb["模板"][f"S{row}"].value for row in (10, 11, 12)] == [
            urls[str(draft.skus[0].id)], urls[str(draft.skus[1].id)], None,
        ]
    finally:
        wb.close()
    draft.skus[2].upload_sku_image = True
    del urls[str(draft.skus[2].id)]
    report = export_batch("sku-images", [draft], {str(draft.id): bundle}, tmp_path,
                          template.template_path, template.mapping_path, template_key=key)
    assert report["import_ready_row_count"] == 0
    assert report["sku_count"] == 3
    assert any(issue["code"] == "SKU_IMAGE_UPLOAD_FAILED" and issue["sku"] == "SKU-3"
               for issue in report["issues"])


def test_crossborder_spec_copy_errors_point_to_editable_field():
    draft = draft_for("miaoshou-crossborder-v1")
    draft.skus[0].spec_1.value = "蓝色"
    assert any(issue.code == "CROSSBORDER_COPY_REVIEW" and issue.field == "skus.0.spec_1"
               for issue in validate_product(draft, "miaoshou-crossborder-v1"))


def test_spec_dimension_limits_are_exposed_by_template_api():
    from app.api.batch_routes import list_platform_templates

    limits = {template.key: template.max_spec_dimensions for template in list_platform_templates("test")}
    assert limits == {"amazon-us-v1": 3, "douyin-miaoshou-v1": 3, "miaoshou-crossborder-v1": 2}
