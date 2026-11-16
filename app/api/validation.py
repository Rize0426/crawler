"""运行前的服务端业务校验，前端校验不能替代本模块。"""

import re

from app.domain.contracts import AssetRole, FieldSource, IssueLevel, ProductDraft, ValidationIssue
from app.export.templates import get_platform_template


def validate_product(product: ProductDraft, template_key: str = "amazon-us-v1") -> list[ValidationIssue]:
    template = get_platform_template(template_key)
    preparation_issues = []
    from app.importers.title_ocr import title_review_pending

    if title_review_pending(product, template_key):
        review_fields = "商品标题" if template_key == "amazon-us-v1" else "商品标题和主标题"
        preparation_issues.append(ValidationIssue(
            level=IssueLevel.ERROR, code="TITLE_SOURCE_REVIEW_REQUIRED",
            message=f"商品名称原图文字核验未通过，请在“原图名称核对”中填写{review_fields}，并点击“确认以上名称并保存”",
            product_id=product.id, field="title" if template_key == "amazon-us-v1" else "main_image_title",
        ))
    saved = product.form_data.get("_preparation")
    if isinstance(saved, dict):
        from app.product_preparation import preparation_current

        if not preparation_current(product, template_key) or "publication" in saved.get("errors", {}):
            preparation_issues.append(ValidationIssue(
                level=IssueLevel.ERROR, code="PREPARATION_PUBLICATION_PENDING",
                message="发布文案待更新；补齐阻塞项后点击“确认并运行”将自动更新，也可先手动更新文案",
                product_id=product.id, field="title",
            ))
    if template_key == "miaoshou-crossborder-v1":
        from app.export.crossborder import publication_issues

        return preparation_issues + _validate_douyin_miaoshou(product) + publication_issues(product)
    if template.validation_profile == "douyin-miaoshou-v1":
        return preparation_issues + _validate_douyin_miaoshou(product)
    if template.validation_profile != "amazon-us":
        raise ValueError(f"UNSUPPORTED_VALIDATION_PROFILE: {template.validation_profile}")
    issues: list[ValidationIssue] = preparation_issues
    listing_title = product.listing.english_title.value or product.title.value
    required_product_fields = {
        "spu": (product.spu.value, "SPU（商品组编码）"),
        "listing.english_title": (listing_title, "Amazon 英文标题"),
        "category_id": (product.category_id.value, "平台类目 ID"),
        "brand_id": (product.brand_id.value, "品牌 ID"),
        "weight": (product.weight.value, "重量"),
        "product_length": (product.product_length.value, "商品长度"),
        "product_width": (product.product_width.value, "商品宽度"),
        "product_height": (product.product_height.value, "商品高度"),
    }
    for field_name, (value, label) in required_product_fields.items():
        if value not in (None, ""):
            continue
        issues.append(ValidationIssue(
            level=IssueLevel.ERROR, code="REQUIRED_FIELD", message=f"{label}不能为空",
            product_id=product.id, field=field_name,
        ))

    title = str(listing_title or "")
    if title and (
        not 30 <= len(title) <= 150
        or not re.fullmatch(r"[\x20-\x7E]+", title)
        or not re.search(r"[A-Za-z]", title)
    ):
        issues.append(ValidationIssue(
            level=IssueLevel.ERROR, code="TITLE_FORMAT",
            message="商品标题须为 30-150 个英文可打印字符，并至少包含一个英文字母",
            product_id=product.id, field="listing.english_title",
        ))
    for field_name, value in (
        *[(f"listing.bullet_points.{index}", item.value) for index, item in enumerate(product.listing.bullet_points)],
        ("listing.description", product.listing.description.value),
        ("listing.search_terms", product.listing.search_terms.value),
    ):
        if value not in (None, "") and re.search(r"[\u3400-\u9fff]", str(value)):
            issues.append(ValidationIssue(
                level=IssueLevel.ERROR, code="LISTING_LANGUAGE",
                message="Amazon 美国站 Listing 字段必须转换为英文后才能发布",
                product_id=product.id, field=field_name,
            ))

    def validate_id(field_name: str, value: object, label: str, minimum: int, maximum: int) -> None:
        """验证以字符串保存的平台 ID，避免浏览器改写前导零。"""

        if value in (None, ""):
            return
        raw = str(value)
        if not raw.isascii() or not raw.isdigit() or not minimum <= int(raw) <= maximum:
            issues.append(ValidationIssue(
                level=IssueLevel.ERROR, code="ID_FORMAT",
                message=f"{label}请输入 {minimum}-{maximum} 的纯数字",
                product_id=product.id, field=field_name,
            ))

    validate_id("category_id", product.category_id.value, "平台类目 ID", 1, 99999)
    validate_id("brand_id", product.brand_id.value, "品牌 ID", 0, 999999)
    validate_id("size_template_id", product.size_template_id.value, "尺码表 ID", 0, 999999)

    for field_name, value, label in (
        ("weight", product.weight.value, "重量"),
        ("product_length", product.product_length.value, "商品长度"),
        ("product_width", product.product_width.value, "商品宽度"),
        ("product_height", product.product_height.value, "商品高度"),
    ):
        if value not in (None, "") and float(value) <= 0:
            issues.append(ValidationIssue(
                level=IssueLevel.ERROR, code="POSITIVE_VALUE_REQUIRED", message=f"{label}必须大于 0",
                product_id=product.id, field=field_name,
            ))
    if not product.assets:
        issues.append(ValidationIssue(
            level=IssueLevel.ERROR, code="IMAGE_REQUIRED", message="至少需要一张可识别的商品图片",
            product_id=product.id, field="assets",
        ))
    elif sum(asset.valid and asset.role.value == "main" for asset in product.assets) != 1:
        issues.append(ValidationIssue(
            level=IssueLevel.ERROR, code="MAIN_IMAGE_REQUIRED", message="必须且只能指定一张商品主图",
            product_id=product.id, field="assets",
        ))
    sku_by_id = {sku.id: (index, sku) for index, sku in enumerate(product.skus)}
    spec_fields = {
        AssetRole.SPEC_1_IMAGE: "spec_1",
        AssetRole.SPEC_2_IMAGE: "spec_2",
        AssetRole.SPEC_3_IMAGE: "spec_3",
    }
    slotted_roles = {AssetRole.SKU, *spec_fields}
    for asset in product.assets:
        if not asset.valid or asset.role not in slotted_roles:
            continue
        if asset.sku_id is None:
            issues.append(ValidationIssue(
                level=IssueLevel.ERROR, code="IMAGE_SKU_REQUIRED",
                message="SKU 图片和规格图片必须关联到具体 SKU",
                product_id=product.id, field="assets",
            ))
            continue
        linked = sku_by_id.get(asset.sku_id)
        if linked is None:
            issues.append(ValidationIssue(
                level=IssueLevel.ERROR, code="IMAGE_SKU_NOT_FOUND",
                message="图片关联的 SKU 已不存在，请重新选择",
                product_id=product.id, field="assets",
            ))
            continue
        sku_index, linked_sku = linked
        spec_field = spec_fields.get(asset.role)
        if spec_field and getattr(linked_sku, spec_field).value in (None, ""):
            issues.append(ValidationIssue(
                level=IssueLevel.ERROR, code="SPEC_IMAGE_WITHOUT_VALUE",
                message=f"第 {sku_index + 1} 个变体未填写对应规格，不能关联该规格图片",
                product_id=product.id, sku=linked_sku.sku.value,
                field=f"skus.{sku_index}.{spec_field}",
            ))
    for index, sku in enumerate(product.skus):
        for field_name, value, label in (
            ("sku", sku.sku.value, "SKU 编码"),
            ("price", sku.price.value, "售价"),
            ("stock", sku.stock.value, "库存"),
            ("spec_1", sku.spec_1.value, "规格 1"),
        ):
            if value in (None, ""):
                issues.append(ValidationIssue(
                    level=IssueLevel.ERROR, code="REQUIRED_FIELD", message=f"第 {index + 1} 个变体的{label}不能为空",
                    product_id=product.id, spu=product.spu.value, field=f"skus.{index}.{field_name}",
                ))
        sku_value = str(sku.sku.value or "")
        if len(sku_value) > 150:
            issues.append(ValidationIssue(
                level=IssueLevel.ERROR, code="SKU_TOO_LONG", message=f"第 {index + 1} 个变体的 SKU 编码最多 150 个字符",
                product_id=product.id, spu=product.spu.value, sku=sku_value, field=f"skus.{index}.sku",
            ))
        stock = sku.stock.value
        if stock not in (None, "") and (isinstance(stock, bool) or int(stock) != stock or not 0 <= int(stock) <= 99999):
            issues.append(ValidationIssue(
                level=IssueLevel.ERROR, code="STOCK_FORMAT", message=f"第 {index + 1} 个变体的库存须为 0-99999 的整数",
                product_id=product.id, spu=product.spu.value, sku=sku_value, field=f"skus.{index}.stock",
            ))
        for field_name in ("sku_spec_name", "spec_1", "spec_2", "spec_3"):
            if re.search(r"[\u3400-\u9fff]", str(getattr(sku, field_name).value or "")):
                issues.append(ValidationIssue(
                    level=IssueLevel.ERROR, code="SPEC_LANGUAGE",
                    message=f"第 {index + 1} 个变体的规格名称和值必须转换为英文，例如 color:Caramel Brown",
                    product_id=product.id, spu=product.spu.value, sku=sku_value,
                    field=f"skus.{index}.{field_name}",
                ))
        # 规格2、规格3是可选项：为空时不阻断导出，有值时仍严格校验键值格式。
        for field_name, value, label in (
            ("spec_1", sku.spec_1.value, "规格 1"),
            ("spec_2", sku.spec_2.value, "规格 2"),
            ("spec_3", sku.spec_3.value, "规格 3"),
        ):
            raw = str(value or "")
            if field_name in {"spec_2", "spec_3"} and not raw:
                continue
            if raw and ("：" in raw or ":" not in raw or any(not part.strip() for part in raw.split(":", 1))):
                issues.append(ValidationIssue(
                    level=IssueLevel.ERROR, code="SPEC_FORMAT",
                    message=f"第 {index + 1} 个变体的{label}须使用英文半角冒号，例如 color:Black",
                    product_id=product.id, spu=product.spu.value, sku=sku_value, field=f"skus.{index}.{field_name}",
                ))
        if sku.upload_sku_image and not any(
            asset.valid and asset.role == AssetRole.SKU and asset.sku_id == sku.id
            for asset in product.assets
        ):
            issues.append(ValidationIssue(
                level=IssueLevel.ERROR, code="SKU_IMAGE_REQUIRED",
                message=f"第 {index + 1} 个变体已勾选上传 SKU 图片，请选择并关联一张图片",
                product_id=product.id, spu=product.spu.value, sku=sku_value,
                field=f"skus.{index}.upload_sku_image",
            ))
    # LLM/视觉推测事实未经人工确认时禁止进入 ready。
    automatic_sources = {FieldSource.LLM, FieldSource.VISION}
    fields = {
        "category_id": product.category_id,
        "brand_id": product.brand_id,
        "weight": product.weight,
    }
    for name, field in fields.items():
        if field.value is not None and field.source in automatic_sources and not field.confirmed:
            issues.append(ValidationIssue(
                level=IssueLevel.ERROR, code="UNCONFIRMED_INFERENCE",
                message="模型推测值必须人工确认", product_id=product.id, field=name,
            ))
    return issues


def validate_products(
    products: list[ProductDraft], template_key: str = "amazon-us-v1", *, defer_preparation: bool = False,
) -> list[ValidationIssue]:
    """校验整批商品，并阻止跨商品 SPU/SKU 冲突进入同一导出表。"""

    issues = [
        issue
        for product in products
        for issue in validate_product(product, template_key)
    ]
    if defer_preparation:
        prepared_ids = {
            product.id for product in products if isinstance(product.form_data.get("_preparation"), dict)
        }
        copy_codes = {
            "PREPARATION_PUBLICATION_PENDING", "CROSSBORDER_TRANSLATION_FAILED",
            "CROSSBORDER_COPY_REVIEW", "CROSSBORDER_TITLE_REQUIRED", "TITLE_FORMAT",
            "LISTING_LANGUAGE", "SPEC_LANGUAGE", "SPEC_FORMAT", "TITLE_TOO_LONG",
        }
        for issue in issues:
            if issue.product_id in prepared_ids and (
                issue.code in copy_codes
                or (issue.code == "REQUIRED_FIELD" and issue.field in {"title", "listing.english_title"})
            ):
                issue.level = IssueLevel.WARNING
                issue.message += "（确认运行后在后台修复，生图前仍须通过校验）"
    spu_owners: dict[str, list[ProductDraft]] = {}
    sku_owners: dict[str, list[tuple[ProductDraft, int, str]]] = {}
    for product in products:
        spu = str(product.spu.value or "").strip()
        if spu:
            spu_owners.setdefault(spu, []).append(product)
        for index, sku in enumerate(product.skus):
            value = str(sku.sku.value or "").strip()
            if value:
                sku_owners.setdefault(value, []).append((product, index, value))

    for owners in spu_owners.values():
        if len(owners) < 2:
            continue
        value = str(owners[0].spu.value or "").strip()
        for product in owners:
            issues.append(ValidationIssue(
                level=IssueLevel.ERROR,
                code="DUPLICATE_BATCH_SPU",
                message=f"同一批次内商品 ID/SPU 重复：{value}",
                product_id=product.id,
                spu=str(product.spu.value or ""),
                field="spu",
            ))
    for owners in sku_owners.values():
        if len(owners) < 2:
            continue
        value = owners[0][2]
        for product, index, _ in owners:
            issues.append(ValidationIssue(
                level=IssueLevel.ERROR,
                code="DUPLICATE_BATCH_SKU",
                message=f"同一批次内 SKU 编码重复：{value}",
                product_id=product.id,
                spu=str(product.spu.value or ""),
                sku=value,
                field=f"skus.{index}.sku",
            ))
    return issues


def _validate_douyin_miaoshou(product: ProductDraft) -> list[ValidationIssue]:
    """妙手 v1 的本地合同；不套用 Amazon 类目、品牌、重量和英文规则。"""

    issues: list[ValidationIssue] = []
    title = str(product.title.value or product.listing.english_title.value or "").strip()
    for field, value, label in (("spu", product.spu.value, "商品ID"), ("title", title, "商品标题")):
        if value in (None, ""):
            issues.append(ValidationIssue(
                level=IssueLevel.ERROR, code="REQUIRED_FIELD", message=f"{label}不能为空",
                product_id=product.id, field=field,
            ))
    if title and len(title) > 150:
        issues.append(ValidationIssue(
            level=IssueLevel.ERROR, code="TITLE_TOO_LONG", message="商品标题最多 150 个字符",
            product_id=product.id, field="title",
        ))
    valid_main_assets = [
        asset for asset in product.assets
        if asset.valid and asset.role == AssetRole.MAIN
    ]
    if not valid_main_assets:
        issues.append(ValidationIssue(
            level=IssueLevel.ERROR, code="MAIN_IMAGE_REQUIRED", message="必须指定一张有效商品主图",
            product_id=product.id, field="assets",
        ))
    elif len(valid_main_assets) > 1:
        issues.append(ValidationIssue(
            level=IssueLevel.ERROR, code="MULTIPLE_MAIN_IMAGES", message="只能指定一张有效商品主图",
            product_id=product.id, field="assets",
        ))
    sku_values: set[str] = set()
    for index, sku in enumerate(product.skus):
        sku_value = str(sku.sku.value or "").strip()
        prefix = f"skus.{index}"
        if not sku_value:
            issues.append(ValidationIssue(
                level=IssueLevel.ERROR, code="REQUIRED_FIELD", message=f"第 {index + 1} 个 SKU 编码不能为空",
                product_id=product.id, spu=str(product.spu.value or ""), field=f"{prefix}.sku",
            ))
        elif sku_value in sku_values:
            issues.append(ValidationIssue(
                level=IssueLevel.ERROR, code="DUPLICATE_SKU", message=f"SKU 编码重复：{sku_value}",
                product_id=product.id, spu=str(product.spu.value or ""), sku=sku_value, field=f"{prefix}.sku",
            ))
        sku_values.add(sku_value)
        if sku.price.value in (None, "") or isinstance(sku.price.value, bool) or float(sku.price.value) < 0:
            issues.append(ValidationIssue(
                level=IssueLevel.ERROR, code="REQUIRED_FIELD" if sku.price.value in (None, "") else "PRICE_FORMAT",
                message=f"第 {index + 1} 个 SKU 价格不能为空" if sku.price.value in (None, "") else f"第 {index + 1} 个 SKU 价格必须为非负数",
                product_id=product.id, spu=str(product.spu.value or ""), sku=sku_value, field=f"{prefix}.price",
            ))
        if sku.stock.value in (None, "") or isinstance(sku.stock.value, bool) or int(sku.stock.value) != sku.stock.value or int(sku.stock.value) < 0:
            issues.append(ValidationIssue(
                level=IssueLevel.ERROR, code="REQUIRED_FIELD" if sku.stock.value in (None, "") else "STOCK_FORMAT",
                message=f"第 {index + 1} 个 SKU 库存不能为空" if sku.stock.value in (None, "") else f"第 {index + 1} 个 SKU 库存必须为非负整数",
                product_id=product.id, spu=str(product.spu.value or ""), sku=sku_value, field=f"{prefix}.stock",
            ))
        specs = [str(getattr(sku, name).value or "").strip() for name in ("spec_1", "spec_2", "spec_3")]
        if any(specs[index:] for index in range(len(specs))):
            # 保持规格列顺序一致：出现规格 2/3 时不能跳过前一列。
            first_blank = next((pos for pos, value in enumerate(specs) if not value), len(specs))
            if any(value for value in specs[first_blank:]):
                issues.append(ValidationIssue(
                    level=IssueLevel.ERROR, code="SPEC_ORDER", message="规格必须按规格1、规格2、规格3顺序填写",
                    product_id=product.id, spu=str(product.spu.value or ""), sku=sku_value, field=f"{prefix}.spec",
                ))
    return issues
