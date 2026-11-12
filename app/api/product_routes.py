"""Business-domain API routes."""

from __future__ import annotations

from fastapi import APIRouter
from app.api.route_support import *  # noqa: F401,F403
from app.api.route_support import _owned_batch, _remove_storage_path, _require_editable_products
from app.api.schemas import ProductPricingRequest
from app.domain.pricing import ProductPricing, calculate_product_pricing

router = APIRouter(prefix="/api/v1")


@router.post("/product-pricing", response_model=ProductPricing)
def preview_product_pricing(payload: ProductPricingRequest, user_id: User) -> ProductPricing:
    try:
        return calculate_product_pricing(payload.dimensions_mm, payload.settings)
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error


def _editable_product(db: Session, product_id: UUID, user_id: str, version: int) -> ProductRecord:
    """图片编辑与草稿保存共用所有权、执行锁和乐观版本检查。"""

    reference = db.get(ProductRecord, product_id)
    if not reference:
        raise HTTPException(status_code=404, detail="商品不存在")
    batch = _owned_batch(db, reference.batch_id, user_id, for_update=True)
    # 活动批次先拒绝，避免等待 worker 已持有的商品写锁。
    _require_editable_products(batch, [])
    record = db.scalar(select(ProductRecord).where(
        ProductRecord.id == product_id,
    ).options(selectinload(ProductRecord.skus)).with_for_update().execution_options(populate_existing=True))
    if not record:
        raise HTTPException(status_code=404, detail="商品不存在")
    _require_editable_products(batch, [record])
    if record.version != version:
        raise HTTPException(status_code=409, detail={
            "code": "VERSION_CONFLICT", "server_version": record.version, "server_draft": record.draft,
        })
    return record


@router.post("/batches/{batch_id}/products", response_model=ProductDraft, status_code=201)
def create_product(batch_id: UUID, draft: ProductDraft, db: Db, user_id: User) -> ProductDraft:
    batch = _owned_batch(db, batch_id, user_id, for_update=True)
    _require_editable_products(batch, [])
    existing = db.get(ProductRecord, draft.id)
    if existing is not None:
        if existing.batch_id != batch_id:
            raise HTTPException(status_code=409, detail="商品 ID 已被其他批次使用")
        return product_from_record(existing)
    count = db.scalar(
        select(func.count()).select_from(ProductRecord).where(ProductRecord.batch_id == batch_id)
    ) or 0
    if count >= get_settings().max_batch_products:
        raise HTTPException(status_code=422, detail="单批最多 20 个商品")
    draft.batch_id = batch_id
    draft.form_data.pop("_processing_action_reference", None)
    if batch.template_key == "miaoshou-crossborder-v1":
        draft.form_data["publication_template"] = batch.template_key
        draft.refresh_processing_price()
    record = ProductRecord(
        id=draft.id, batch_id=batch_id, version=draft.version, status=draft.status.value,
        spu=draft.spu.value, draft=draft.model_dump(mode="json"),
    )
    db.add(record)
    db.flush()
    sync_product_children(db, record, draft)
    db.commit()
    return draft


@router.post("/products/{product_id}/assets", response_model=ProductDraft, status_code=201)
def upload_product_assets(
    product_id: UUID, db: Db, user_id: User,
    files: list[UploadFile] = File(...),
    version: int = Form(..., ge=1),
    role: AssetRole = Form(AssetRole.OTHER),
) -> ProductDraft:
    """将图片直接加入已有商品，整组校验成功后才写入草稿。"""

    record = _editable_product(db, product_id, user_id, version)
    draft = product_from_record(record)
    settings = get_settings()
    if not files:
        raise HTTPException(status_code=422, detail="请选择图片")
    if len(draft.assets) + len(files) > settings.max_product_images:
        raise HTTPException(status_code=422, detail=f"单商品最多 {settings.max_product_images} 张图片")
    suffixes = [Path(upload.filename or "").suffix.lower() for upload in files]
    if any(suffix not in {".jpg", ".jpeg", ".png", ".webp"} for suffix in suffixes):
        raise HTTPException(status_code=422, detail="仅支持 JPG、JPEG、PNG 或 WebP 图片")
    folder = settings.storage_root / "batches" / str(record.batch_id) / "product-assets" / str(product_id) / str(uuid4())
    folder.mkdir(parents=True, exist_ok=False)
    position = max((asset.position for asset in draft.assets), default=-1) + 1
    new_assets: list[InputAsset] = []
    total_bytes = 0
    try:
        for index, (upload, suffix) in enumerate(zip(files, suffixes)):
            path = folder / f"{uuid4()}{suffix}"
            with path.open("wb") as target:
                while chunk := upload.file.read(1024 * 1024):
                    total_bytes += len(chunk)
                    if total_bytes > settings.max_upload_bytes:
                        raise HTTPException(status_code=422, detail="图片总大小超过上传限制")
                    target.write(chunk)
            try:
                with Image.open(path) as decoded:
                    width, height = decoded.size
                    mime = Image.MIME.get(decoded.format or "")
                    if width * height > settings.max_image_pixels:
                        raise ValueError("图片像素尺寸过大")
                    if mime not in {"image/jpeg", "image/png", "image/webp"}:
                        raise ValueError("图片内容类型不受支持")
                    decoded.verify()
                with Image.open(path) as decoded:
                    decoded.load()
            except (UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError) as error:
                raise HTTPException(status_code=422, detail=f"图片无法解码：{upload.filename}") from error
            new_assets.append(InputAsset(
                role=AssetRole.OTHER if role == AssetRole.MAIN and index else role,
                path=str(path.resolve()), filename=Path(upload.filename or path.name).name[:255],
                mime_type=mime, width=width, height=height,
                sha256=hashlib.sha256(path.read_bytes()).hexdigest(), position=position + index,
            ))
        if role == AssetRole.MAIN:
            for asset in draft.assets:
                if asset.role == AssetRole.MAIN:
                    asset.role = AssetRole.OTHER
                    asset.sku_id = None
        draft.assets.extend(new_assets)
        draft.version = record.version + 1
        record.version = draft.version
        record.draft = draft.model_dump(mode="json")
        sync_product_children(db, record, draft)
        db.commit()
    except Exception:
        db.rollback()
        _remove_storage_path(folder)
        raise
    return draft


@router.patch("/products/{product_id}", response_model=ProductDraft)
def patch_product(product_id: UUID, payload: ProductPatch, db: Db, user_id: User) -> ProductDraft:
    """保存前按批次、商品顺序加锁，运行开始后不再接受新表单版本。"""

    return _save_product_patch(product_id, payload, db, user_id)


@router.post("/products/{product_id}/retranslate", response_model=ProductDraft)
def retranslate_product(product_id: UUID, payload: ProductPatch, db: Db, user_id: User) -> ProductDraft:
    """Retry template English copy, preserving source fields on failure."""

    return _save_product_patch(product_id, payload, db, user_id, force_translation=True)


def _save_product_patch(
    product_id: UUID, payload: ProductPatch, db: Session, user_id: str, *, force_translation: bool = False,
) -> ProductDraft:
    record = _editable_product(db, product_id, user_id, payload.version)
    if payload.draft.id != product_id or payload.draft.batch_id not in (None, record.batch_id):
        raise HTTPException(status_code=422, detail="草稿与当前商品不匹配")
    draft = payload.draft.model_copy(deep=True)
    draft.id, draft.batch_id = record.id, record.batch_id
    if force_translation:
        batch = _owned_batch(db, record.batch_id, user_id)
        if batch.template_key not in {"miaoshou-crossborder-v1", "amazon-us-v1"}:
            raise HTTPException(status_code=422, detail="当前模板不支持英文重译")
        draft.form_data["publication_template"] = batch.template_key
    # Source provenance and action evidence are server-owned, never form-editable.
    action_reference = record.draft.get("form_data", {}).get("_processing_action_reference")
    draft.form_data.pop("_processing_action_reference", None)
    if action_reference:
        draft.form_data["_processing_action_reference"] = action_reference
    # A client cannot disable automatic pricing by removing the processing marker.
    stored_profile = record.draft.get("form_data", {}).get("product_processing_profile")
    if stored_profile in {"miaoshou-v1", "amazon-us-v1"}:
        draft.form_data["product_processing_profile"] = stored_profile
    if record.draft.get("form_data", {}).get("publication_template") == "miaoshou-crossborder-v1":
        draft.form_data["publication_template"] = "miaoshou-crossborder-v1"
    for name in ("_crossborder_source_copy", "_crossborder_copy", "_publication_copy_audit", "_crossborder_copy_error", "_amazon_copy_error",
                 "_preparation", "_processing_extraction", "_processing_detail_sources", "_processing_detail_image_sha256"):
        draft.form_data.pop(name, None)
        if name in record.draft.get("form_data", {}):
            draft.form_data[name] = record.draft["form_data"][name]
    try:
        draft.refresh_processing_price()
        from app.domain.main_image import normalize_primary_sku_color

        template_key = _owned_batch(db, record.batch_id, user_id).template_key
        if template_key == "amazon-us-v1":
            from app.generation.detail_content import discard_amazon_attributes

            discard_amazon_attributes(draft)
            draft.form_data["publication_template"] = template_key
        normalize_primary_sku_color(draft, template_key)
        if not force_translation and "_preparation" not in draft.form_data and template_key == "miaoshou-crossborder-v1":
            from app.export.crossborder import copy_fields, publication_issues

            previous = ProductDraft.model_validate(record.draft)
            if copy_fields(previous) != copy_fields(draft) or publication_issues(draft):
                draft.form_data["_preparation"] = {
                    "status": "needs_review", "errors": {"publication": ["等待确认运行后更新文案"]},
                    "refresh_pending": True,
                }
        if force_translation and "_preparation" in draft.form_data:
            from app.config import load_dotenv
            from app.paths import ROOT
            from app.product_preparation import preparation_signature, refresh_prepared_content
            from app.http_client import HttpRequestError

            saved = draft.form_data["_preparation"]
            signature = preparation_signature(draft)
            try:
                refresh_prepared_content(draft, load_dotenv(ROOT / ".env"),
                                         template_key=template_key, force=True)
            except (HttpRequestError, ValueError) as error:
                saved.update(status="needs_review", attempted_signature=signature,
                             repair_error=str(error)[:500])
        elif force_translation and draft.form_data.get("publication_template") == "miaoshou-crossborder-v1":
            from app.config import load_dotenv
            from app.export.crossborder import adapt_crossborder_copy
            from app.paths import ROOT

            draft, audit = adapt_crossborder_copy(draft, load_dotenv(ROOT / ".env"), force=force_translation)
            draft.form_data["_publication_copy_audit"] = audit
        elif force_translation:
            from app.config import load_dotenv
            from app.export.copy_adapter import adapt_listing_for_template
            from app.paths import ROOT

            draft, audit = adapt_listing_for_template(draft, "amazon-us-v1", load_dotenv(ROOT / ".env"))
            draft.form_data["_publication_copy_audit"] = audit
        elif "_preparation" in draft.form_data:
            from app.product_preparation import preparation_current

            saved = draft.form_data["_preparation"]
            saved["refresh_pending"] = (
                not preparation_current(draft) or "publication" in saved.get("errors", {})
            )
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    draft.id = record.id
    draft.batch_id = record.batch_id
    draft.version = record.version + 1
    record.version = draft.version
    record.spu = draft.spu.value
    record.status = draft.status.value
    record.draft = draft.model_dump(mode="json")
    sync_product_children(db, record, draft)
    db.commit()
    return draft


@router.get("/products/{product_id}", response_model=ProductDraft)
def get_product(product_id: UUID, db: Db, user_id: User) -> ProductDraft:
    record = db.get(ProductRecord, product_id)
    if not record:
        raise HTTPException(status_code=404, detail="商品不存在")
    _owned_batch(db, record.batch_id, user_id)
    return product_from_record(record)


@router.delete("/products/{product_id}/assets/{asset_id}", response_model=ProductDraft)
def delete_product_asset(
    product_id: UUID, asset_id: UUID, db: Db, user_id: User,
    version: int = Query(..., ge=1),
) -> ProductDraft:
    """移除当前商品的图片关联，保留导入源文件与历史执行输入。"""

    record = _editable_product(db, product_id, user_id, version)
    draft = product_from_record(record)
    if not any(asset.id == asset_id for asset in draft.assets):
        raise HTTPException(status_code=404, detail="商品图片不存在")
    draft.assets = [asset for asset in draft.assets if asset.id != asset_id]
    draft.version = record.version + 1
    record.version = draft.version
    record.draft = draft.model_dump(mode="json")
    sync_product_children(db, record, draft)
    db.commit()
    return draft


@router.post("/products/{product_id}/confirm", response_model=ProductDraft)
def confirm_product(product_id: UUID, db: Db, user_id: User) -> ProductDraft:
    reference = db.get(ProductRecord, product_id)
    if not reference:
        raise HTTPException(status_code=404, detail="商品不存在")
    record = _editable_product(db, product_id, user_id, reference.version)
    batch = _owned_batch(db, record.batch_id, user_id)
    draft = product_from_record(record)
    if draft.status == ProductStatus.READY:
        return draft
    batch_drafts = [
        product_from_record(item)
        for item in db.scalars(
            select(ProductRecord)
            .where(ProductRecord.batch_id == batch.id)
            .order_by(ProductRecord.created_at, ProductRecord.id)
        ).all()
    ]
    issues = [
        issue for issue in validate_products(batch_drafts, batch.template_key, defer_preparation=True)
        if issue.product_id == draft.id and issue.level.value == "error"
    ]
    if issues:
        raise HTTPException(status_code=422, detail=[issue.model_dump(mode="json") for issue in issues])
    try:
        ensure_product_transition(draft.status, ProductStatus.READY)
    except ValueError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    draft.status = ProductStatus.READY
    draft.version += 1
    record.status = draft.status.value
    record.version = draft.version
    record.draft = draft.model_dump(mode="json")
    refresh_batch_status(db, record.batch_id)
    db.commit()
    return draft


