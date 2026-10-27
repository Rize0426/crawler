"""Business-domain API routes."""

from __future__ import annotations

from fastapi import APIRouter
from app.api.route_support import *  # noqa: F401,F403
from app.api.route_support import _owned_batch, _require_editable_products, _try_lock_import_worker, _try_lock_product_workers, _managed_storage_target, _move_to_tombstone

router = APIRouter(prefix="/api/v1")


@router.post("/batches/{batch_id}/product-processing", status_code=202)
def upload_product_processing(
    batch_id: UUID, db: Db, user_id: User,
    files: list[UploadFile] = File(...),
    mode: str = Form(default="single_product"),
) -> dict[str, object]:
    from app.product_processing import PROCESSING_PROFILES

    batch = _owned_batch(db, batch_id, user_id, for_update=True)
    if batch.template_key not in PROCESSING_PROFILES:
        raise HTTPException(status_code=422, detail="当前模板尚未配置商品处理字段规则")
    if mode not in {"single_product", "per_image"}:
        raise HTTPException(status_code=422, detail="无效的商品分组方式")
    return _enqueue_uploads(batch_id, db, user_id, files, "product_processing", mode)


@router.post("/batches/{batch_id}/imports", status_code=202)
def upload_import(
    batch_id: UUID,
    db: Db,
    user_id: User,
    files: list[UploadFile] = File(...),
    kind: str = Form(default="auto"),
) -> dict[str, object]:
    if kind == "product_processing":
        raise HTTPException(status_code=422, detail="请通过商品处理入口上传图片")
    return _enqueue_uploads(batch_id, db, user_id, files, kind)


def _enqueue_uploads(
    batch_id: UUID, db: Session, user_id: str, files: list[UploadFile],
    kind: str, processing_mode: str | None = None,
) -> dict[str, object]:
    batch = _owned_batch(db, batch_id, user_id, for_update=True)
    _require_editable_products(batch, [])
    settings = get_settings()
    max_files = settings.max_product_images if processing_mode == "single_product" else settings.max_batch_products
    if not files or len(files) > max_files:
        raise HTTPException(status_code=422, detail=f"请选择 1 至 {max_files} 个文件")
    archive_suffixes = {".zip", ".rar"}
    allowed = archive_suffixes | {".txt", ".docx", ".json", ".jpg", ".jpeg", ".png", ".webp"}
    if processing_mode:
        allowed = {".jpg", ".jpeg", ".png", ".webp"}
    suffixes = [Path(upload.filename or "upload").suffix.lower() for upload in files]
    unsupported = [upload.filename for upload, suffix in zip(files, suffixes) if suffix not in allowed]
    if unsupported:
        raise HTTPException(status_code=422, detail=f"不支持的文件类型: {', '.join(str(item) for item in unsupported)}")
    archive_count = sum(suffix in archive_suffixes for suffix in suffixes)
    loose_count = len(files) if processing_mode == "per_image" else int(any(suffix not in archive_suffixes for suffix in suffixes))
    existing_count = db.scalar(
        select(func.count()).select_from(ProductRecord).where(ProductRecord.batch_id == batch_id)
    ) or 0
    reserved_count = db.scalar(select(func.count()).select_from(ImportRecord).where(
        ImportRecord.batch_id == batch_id,
        ImportRecord.status.in_({"pending", "parsing", "waiting_rate_limit"}),
    )) or 0
    if existing_count + reserved_count + archive_count + loose_count > settings.max_batch_products:
        raise HTTPException(status_code=422, detail="导入后将超过单批 20 个商品的限制")

    created: list[str] = []
    created_folders: list[Path] = []
    loose_uploads = [(upload, suffix) for upload, suffix in zip(files, suffixes) if suffix not in archive_suffixes]
    grouped_uploads: list[tuple[list[tuple[UploadFile, str]], str]] = [
        ([(upload, suffix)], suffix.lstrip("."))
        for upload, suffix in zip(files, suffixes)
        if suffix in archive_suffixes
    ]
    if processing_mode == "per_image":
        grouped_uploads = [([item], "product_processing") for item in loose_uploads]
    elif loose_uploads:
        grouped_uploads.append((loose_uploads, "loose_group"))

    for uploads, group_kind in grouped_uploads:
        import_id = uuid4()
        folder = settings.storage_root / "batches" / str(batch_id) / "imports" / str(import_id)
        folder.mkdir(parents=True, exist_ok=False)
        created_folders.append(folder)
        stored: list[Path] = []
        total_bytes = 0
        for index, (upload, suffix) in enumerate(uploads, 1):
            # 原始文件名只用于展示，实际存储使用有序内部名称。
            target = folder / f"source-{index:03d}{suffix}"
            with target.open("wb") as output:
                while chunk := upload.file.read(1024 * 1024):
                    total_bytes += len(chunk)
                    if total_bytes > settings.max_upload_bytes:
                        for created_folder in created_folders:
                            shutil.rmtree(created_folder, ignore_errors=True)
                        db.rollback()
                        raise HTTPException(status_code=413, detail="同一商品组文件合计超过 100 MB 限制")
                    output.write(chunk)
            stored.append(target)
            if processing_mode:
                try:
                    with Image.open(target) as image:
                        if image.width * image.height > settings.max_image_pixels or image.format not in {"JPEG", "PNG", "WEBP"}:
                            raise ValueError("Invalid image dimensions or format")
                        image.verify()
                except (OSError, ValueError, UnidentifiedImageError, Image.DecompressionBombError):
                    for created_folder in created_folders:
                        shutil.rmtree(created_folder, ignore_errors=True)
                    db.rollback()
                    raise HTTPException(status_code=422, detail="图片损坏、格式不支持或像素超过限制")
        record_path = stored[0] if group_kind in {"zip", "rar"} else folder
        content_sha256 = import_content_sha256(record_path)
        existing_records = db.scalars(select(ImportRecord).where(
            ImportRecord.batch_id == batch_id,
            ImportRecord.status.in_({"pending", "parsing", "completed"}),
        )).all()
        duplicate = next((
            item for item in existing_records
            if (item.kind == "product_processing") == bool(processing_mode)
            and Path(item.storage_path).exists() and import_content_sha256(Path(item.storage_path)) == content_sha256
        ), None)
        if duplicate:
            for created_folder in created_folders:
                shutil.rmtree(created_folder, ignore_errors=True)
            db.rollback()
            raise HTTPException(status_code=409, detail=f"{uploads[0][0].filename or '文件'} 已在当前批次中提交，请勿重复上传")
        display_name = uploads[0][0].filename or "upload"
        if group_kind == "loose_group" and len(uploads) > 1:
            display_name = f"散装商品资料（{len(uploads)} 个文件）"
        if processing_mode:
            display_name = f"商品处理 · {uploads[0][0].filename or '图片'}" if len(uploads) == 1 else f"商品处理（{len(uploads)} 张参考图）"
        record = ImportRecord(
            id=import_id, batch_id=batch_id, status="pending", kind=group_kind if kind == "auto" else kind,
            original_name=display_name[:255], storage_path=str(record_path.resolve()),
            summary={
                "file_count": len(uploads),
                "filenames": [(item.filename or "upload")[:255] for item, _ in uploads],
                "content_sha256": content_sha256,
                **({"processing_mode": processing_mode} if processing_mode else {}),
            },
        )
        db.add(record)
        created.append(str(import_id))
    db.commit()
    for import_id in created:
        parse_import.send(import_id)
    return {"import_ids": created, "status": "pending"}


@router.post("/batches/{batch_id}/product-processing/{import_id}/retry", status_code=202)
def retry_product_processing(batch_id: UUID, import_id: UUID, db: Db, user_id: User) -> dict[str, str]:
    batch = _owned_batch(db, batch_id, user_id, for_update=True)
    _require_editable_products(batch, [])
    record = db.scalar(select(ImportRecord).where(
        ImportRecord.id == import_id, ImportRecord.batch_id == batch_id,
        ImportRecord.kind == "product_processing",
    ).with_for_update())
    if not record:
        raise HTTPException(status_code=404, detail="商品处理任务不存在")
    if record.status != "failed":
        raise HTTPException(status_code=409, detail="只能重试失败的商品处理任务")
    _try_lock_import_worker(db, record)
    record.status = "pending"
    record.error_code = record.error_message = None
    record.retry_count = 0
    record.next_retry_at = None
    db.commit()
    parse_import.send(str(record.id))
    return {"status": "pending"}


@router.post("/batches/{batch_id}/product-processing/{import_id}/cancel", response_model=MessageResponse)
def cancel_product_processing(batch_id: UUID, import_id: UUID, db: Db, user_id: User) -> MessageResponse:
    _owned_batch(db, batch_id, user_id, for_update=True)
    record = db.scalar(select(ImportRecord).where(
        ImportRecord.id == import_id, ImportRecord.batch_id == batch_id,
        ImportRecord.kind == "product_processing",
    ).with_for_update().execution_options(populate_existing=True))
    if not record:
        raise HTTPException(status_code=404, detail="商品处理任务不存在")
    if record.status == "cancelled":
        return MessageResponse(message="商品处理已取消")
    if record.status not in {"pending", "parsing", "waiting_rate_limit"}:
        raise HTTPException(status_code=409, detail="任务已结束，无需取消")
    record.status = "cancelled"
    record.next_retry_at = None
    record.error_code = "PRODUCT_PROCESSING_CANCELLED"
    record.error_message = "商品处理已取消；已发出的模型请求可能仍在结束，但结果不会回填"
    record.summary = {**(record.summary or {}), "processing_stage": "已取消"}
    db.commit()
    return MessageResponse(message="商品处理已取消")


def _template_import_summary(summary: dict[str, object], template_key: str) -> dict[str, object]:
    """读取旧导入记录时按当前模板收口字段名称与必填范围。"""

    template = get_platform_template(template_key)
    normalized = dict(summary)
    if template.form_profile != "miaoshou-v1":
        return normalized
    label_map = {
        "spu": "商品ID", "SPU": "商品ID",
        "商品标题": "中文商品标题", "英文标题": "中文商品标题",
        "SKU": "SKU编码", "价格": "SKU价格", "库存": "SKU库存",
    }
    allowed = {"商品ID", "中文商品标题", "SKU编码", "SKU价格", "SKU库存"}
    for field_key in ("detected_fields", "missing_fields"):
        fields = normalized.get(field_key)
        if not isinstance(fields, list):
            continue
        output: list[str] = []
        for field in fields:
            label = label_map.get(str(field), str(field))
            if label in allowed and label not in output:
                output.append(label)
        normalized[field_key] = output
    return normalized


@router.delete("/batches/{batch_id}/imports/{import_id}", response_model=MessageResponse)
def delete_import(batch_id: UUID, import_id: UUID, db: Db, user_id: User) -> MessageResponse:
    """删除导入记录，并撤销该导入尚未执行的商品草稿。"""

    _owned_batch(db, batch_id, user_id, for_update=True)
    record = db.scalar(
        select(ImportRecord)
        .where(ImportRecord.id == import_id, ImportRecord.batch_id == batch_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if not record:
        raise HTTPException(status_code=404, detail="导入记录不存在")
    if record.status == "parsing":
        raise HTTPException(status_code=409, detail="文件正在解析，请等待解析结束后再删除")
    product_ids: list[UUID] = []
    for value in (record.summary or {}).get("product_ids", []):
        try:
            product_ids.append(UUID(str(value)))
        except ValueError:
            continue
    products = db.scalars(
        select(ProductRecord)
        .where(ProductRecord.batch_id == batch_id, ProductRecord.id.in_(product_ids))
        .order_by(ProductRecord.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).all() if product_ids else []
    removable = {ProductStatus.DRAFT.value, ProductStatus.READY.value, ProductStatus.FAILED.value, ProductStatus.CANCELLED.value}
    if any(product.status not in removable for product in products):
        raise HTTPException(status_code=409, detail="该导入生成的商品已进入执行流程，不能直接删除")
    _try_lock_product_workers(db, [item.id for item in products])
    _try_lock_import_worker(db, record)
    target = _managed_storage_target(Path(record.storage_path))
    deleted_root = get_settings().storage_root / "batches" / str(batch_id) / "imports" / ".deleted"
    tombstone = _move_to_tombstone(target, deleted_root, str(record.id))
    try:
        for product in products:
            db.delete(product)
        db.delete(record)
        db.flush()
        refresh_batch_status(db, batch_id)
        db.commit()
    except Exception:
        db.rollback()
        if tombstone and tombstone.exists() and target is not None and not target.exists():
            tombstone.replace(target)
        raise
    if tombstone:
        shutil.rmtree(tombstone, ignore_errors=True)
    return MessageResponse(message="导入文件及其未执行商品草稿已删除")


def _import_payload(record: ImportRecord, template_key: str = "amazon-us-v1") -> dict[str, object]:
    """统一导入记录的前端响应，避免详情与列表口径漂移。"""

    return {
        "id": record.id, "status": record.status, "kind": record.kind,
        "filename": record.original_name, "error_code": record.error_code,
        "error_message": record.error_message,
        "summary": _template_import_summary(record.summary or {}, template_key),
        "created_at": record.created_at, "updated_at": record.updated_at,
    }


@router.get("/batches/{batch_id}/imports/{import_id}")
def get_import(batch_id: UUID, import_id: UUID, db: Db, user_id: User) -> dict[str, object]:
    batch = _owned_batch(db, batch_id, user_id)
    record = db.scalar(select(ImportRecord).where(ImportRecord.id == import_id, ImportRecord.batch_id == batch_id))
    if not record:
        raise HTTPException(status_code=404, detail="导入记录不存在")
    return _import_payload(record, batch.template_key)


@router.get("/batches/{batch_id}/imports")
def list_imports(batch_id: UUID, db: Db, user_id: User) -> list[dict[str, object]]:
    """列出批次全部解析任务，供页面持续展示成功、失败和待补字段。"""

    batch = _owned_batch(db, batch_id, user_id)
    records = db.scalars(
        select(ImportRecord).where(ImportRecord.batch_id == batch_id).order_by(ImportRecord.created_at.desc())
    ).all()
    return [_import_payload(record, batch.template_key) for record in records]


