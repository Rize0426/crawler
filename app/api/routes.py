"""商品工作台 REST 与 SSE 路由。"""

from __future__ import annotations

import asyncio
import hashlib
import json
import shutil
from datetime import datetime, timezone
from dataclasses import replace
from mimetypes import guess_type
from pathlib import Path
from typing import Annotated, Any
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse, StreamingResponse
from PIL import Image, UnidentifiedImageError
from sqlalchemy import delete, func, select, text
from sqlalchemy.orm import Session, selectinload

from app.api.dependencies import current_user_id
from app.api.schemas import (
    BatchCreate, BatchDetail, BatchRunRequest, BatchSummary, BulkUpdateRequest,
    GeneratedImagesResponse, ManagedFileResponse, MessageResponse, PlatformTemplateResponse,
    ProductPatch, SingleImageJobResponse, SingleImageRetryRequest, ValidationResponse,
)
from app.api.service import batch_detail, batch_summaries, product_from_record, refresh_batch_status, sync_product_children
from app.api.validation import validate_products
from app.db.models import (
    ArtifactRecord, AssetRecord, BatchRecord, ImageGenerationTaskRecord, ImportRecord, ManagedFileRecord,
    JobAttemptRecord, PipelineStepRecord, ProductRecord, SingleImageJobRecord, ValidationIssueRecord,
)
from app.db.session import get_db
from app.worker.dispatch import dispatch_queued_product, prepare_product_dispatch, publish_product_dispatch
from app.domain.contracts import AssetRole, BatchStatus, FieldSource, ImageTextLanguage, InputAsset, ProductDraft, ProductStatus, SourceField
from app.domain.state_machine import ensure_product_transition
from app.export.templates import TEMPLATES, get_platform_template
from app.importers.service import import_content_sha256
from app.pipeline.context import context_from_product
from app.product_sources.contracts import ProductSourceKind
from app.product_sources.routing import source_route_for_language, source_route_for_source
from app.settings import get_settings
from app.worker.actors import (
    approve_product_generated_subjects, finalize_batch_if_terminal, parse_import, recover_stale_jobs,
    run_image_generation_slot, run_product, run_single_image_job,
)


router = APIRouter(prefix="/api/v1")
Db = Annotated[Session, Depends(get_db)]
User = Annotated[str, Depends(current_user_id)]


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _owned_batch(
    db: Session, batch_id: UUID, user_id: str, *, for_update: bool = False,
) -> BatchRecord:
    """修改与入队统一先锁批次，再锁商品，避免并发保存改变运行输入。"""

    statement = select(BatchRecord).where(BatchRecord.id == batch_id, BatchRecord.owner_id == user_id)
    if for_update:
        statement = statement.with_for_update().execution_options(populate_existing=True)
    batch = db.scalar(statement)
    if not batch:
        raise HTTPException(status_code=404, detail="批次不存在")
    return batch


_ACTIVE_PRODUCT_STATUSES = {
    ProductStatus.QUEUED.value, ProductStatus.COLLECTING.value, ProductStatus.RANKING.value,
    ProductStatus.GENERATING_COPY.value, ProductStatus.GENERATING_IMAGES.value,
    ProductStatus.UPLOADING_ASSETS.value, ProductStatus.EXPORTING.value,
}


def _require_editable_products(batch: BatchRecord, records: list[ProductRecord]) -> None:
    """运行中不接受表单改写；终态商品仍可保存后重新确认。"""

    if batch.status in {BatchStatus.QUEUED.value, BatchStatus.RUNNING.value} or any(
        record.status in _ACTIVE_PRODUCT_STATUSES for record in records
    ):
        raise HTTPException(status_code=409, detail="批次正在运行，暂时不能修改商品表单")


def _snapshot_generation_inputs(batch: BatchRecord, draft: ProductDraft) -> None:
    """发出队列消息前固化确认表单，worker 同版本文案回写不能替换输入。"""

    context_from_product(
        draft,
        get_settings().storage_root / "batches" / str(batch.id) / "pipeline" / "products" / str(draft.id),
        config_version=batch.config_version,
        product_source=getattr(batch, "product_source", ProductSourceKind.AMAZON.value),
        image_text_language=batch.image_text_language,
        template_key=batch.template_key,
    )


def _reference_retry_scope(product: ProductRecord, step: PipelineStepRecord | None) -> str | None:
    from app.pipeline.reference_retry import reference_retry_scope

    if step is None or getattr(step, "status", None) != "failed":
        return None
    output = get_settings().storage_root / "batches" / str(product.batch_id) / "pipeline" / "products" / str(product.id)
    return reference_retry_scope(
        output, step.error_code, (getattr(product, "stage_snapshot", None) or {}).get("last_reference_retry_scope"),
    )


def _owned_single_job(
    db: Session, job_id: UUID, user_id: str, *, for_update: bool = False,
) -> SingleImageJobRecord:
    statement = select(SingleImageJobRecord).where(
        SingleImageJobRecord.id == job_id, SingleImageJobRecord.owner_id == user_id,
    )
    if for_update:
        statement = statement.with_for_update()
    job = db.scalar(statement)
    if not job:
        raise HTTPException(status_code=404, detail="单图任务不存在")
    return job


_PRIVATE_JOB_PAYLOAD_KEYS = {
    "file", "path", "output", "output_dir", "storage_path",
    "input_path", "selected_files", "selected_reference_paths",
}


def _redact_job_storage_paths(value: Any) -> Any:
    """递归移除 worker 快照中的服务器本地路径，保留公开 URL 和文件 API。"""

    if isinstance(value, dict):
        return {
            key: _redact_job_storage_paths(item)
            for key, item in value.items()
            if key not in _PRIVATE_JOB_PAYLOAD_KEYS
        }
    if isinstance(value, list):
        return [_redact_job_storage_paths(item) for item in value]
    return value


def _single_job_response(db: Session, job: SingleImageJobRecord) -> SingleImageJobResponse:
    """构建不包含磁盘路径的单图任务响应。"""

    records = db.scalars(select(ManagedFileRecord).where(
        ManagedFileRecord.single_image_job_id == job.id,
        ManagedFileRecord.owner_id == job.owner_id,
    ).order_by(ManagedFileRecord.created_at)).all()
    snapshot = _redact_job_storage_paths(dict(job.stage_snapshot or {}))
    snapshot.pop("selected_reference_paths", None)
    snapshot.pop("reference_candidate_pool", None)
    snapshot.pop("reference_candidate_top", None)
    description = snapshot.get("description")
    if isinstance(description, dict):
        product_source = getattr(job, "product_source", None) or source_route_for_language(
            job.image_text_language
        ).source
        route = source_route_for_source(product_source)
        snapshot["description"] = {
            key: description.get(key) for key in (
                route.title_field,
                route.search_keyword_field,
                route.product_description_field,
                route.exact_queries_field,
                route.reference_queries_field,
                route.must_have_terms_field,
                route.hard_exclusions_field,
                "image_title", "product_name", "product_info", "product_copy_sources",
                "confidence", "uncertainties",
            ) if key in description
        }
    files = [ManagedFileResponse(
        id=item.id, kind=item.kind, slot=item.slot, filename=item.filename,
        mime_type=item.mime_type, url=f"/api/v1/files/{item.id}",
        public_url=item.public_url if item.public_verified else None,
        public_verified=item.public_verified,
    ) for item in records]
    return SingleImageJobResponse(
        id=job.id, status=job.status,
        created_at=getattr(job, "created_at", None),
        updated_at=getattr(job, "updated_at", None),
        product_source=ProductSourceKind(
            getattr(job, "product_source", None)
            or source_route_for_language(job.image_text_language).source.value
        ),
        image_text_language=ImageTextLanguage(job.image_text_language),
        product_title=getattr(job, "input_product_title", None),
        product_name=getattr(job, "input_product_name", None),
        product_info=getattr(job, "input_product_info", None),
        upload_to_oss=job.upload_to_oss, stage_snapshot=snapshot,
        result=_redact_job_storage_paths(job.result or {}), retry_count=job.retry_count,
        next_retry_at=job.next_retry_at.isoformat() if job.next_retry_at else None,
        error_code=job.error_code, error_message=job.error_message, files=files,
    )


@router.get("/single-image-jobs", response_model=list[SingleImageJobResponse])
def list_single_image_jobs(db: Db, user_id: User) -> list[SingleImageJobResponse]:
    """返回当前用户的单图历史，最新创建的任务排在最前。"""

    jobs = db.scalars(
        select(SingleImageJobRecord)
        .where(SingleImageJobRecord.owner_id == user_id)
        .order_by(SingleImageJobRecord.created_at.desc())
    ).all()
    return [_single_job_response(db, job) for job in jobs]


@router.post("/batches", response_model=BatchSummary, status_code=201)
def create_batch(payload: BatchCreate, db: Db, user_id: User) -> BatchSummary:
    template = get_platform_template(payload.template_key)
    if template.copy_language == ImageTextLanguage.ZH_CN and payload.image_text_language != ImageTextLanguage.ZH_CN:
        raise HTTPException(status_code=422, detail="抖音妙手模板 v1 固定使用中文图片文案")
    record = BatchRecord(
        name=payload.name, owner_id=user_id, platform=template.platform,
        marketplace=template.marketplace, language=template.language,
        product_source=payload.product_source.value,
        image_text_language=payload.image_text_language.value,
        template_key=template.key,
    )
    db.add(record)
    db.commit()
    db.refresh(record)
    return BatchSummary(
        id=record.id, name=record.name, status=BatchStatus.DRAFT,
        platform=record.platform, marketplace=record.marketplace,
        language=record.language, template_key=record.template_key,
        product_source=record.product_source,
        image_text_language=record.image_text_language,
    )


@router.get("/platform-templates", response_model=list[PlatformTemplateResponse])
def list_platform_templates(user_id: User) -> list[PlatformTemplateResponse]:
    """向新建批次页面提供唯一可信的模板选项。"""

    return [
        PlatformTemplateResponse(
            key=item.key, label=item.label, platform=item.platform,
            marketplace=item.marketplace, language=item.language,
            rules_summary=item.rules_summary,
            form_profile=item.form_profile,
            title_label=item.title_label,
            title_min_length=item.title_min_length,
            title_max_length=item.title_max_length,
            title_language=item.title_language,
            spec_format=item.spec_format,
            spec_required=item.spec_required,
            image_profile=item.image_profile,
            export_profile=item.export_profile,
        )
        for item in TEMPLATES.values()
    ]


@router.get("/batches", response_model=list[BatchSummary])
def list_batches(db: Db, user_id: User) -> list[BatchSummary]:
    # 列表查询在仓储层保留 owner 过滤，避免跨用户暴露批次。
    records = db.scalars(select(BatchRecord).where(BatchRecord.owner_id == user_id).order_by(BatchRecord.created_at.desc())).all()
    allowed = {record.id for record in records}
    return [item for item in batch_summaries(db) if item.id in allowed]


def _managed_storage_target(path: Path) -> Path | None:
    """解析实际存在的受管文件或目录；缺失路径绝不能降级为删除父目录。"""

    storage_root = get_settings().storage_root.resolve()
    resolved = path.resolve()
    try:
        resolved.relative_to(storage_root)
    except ValueError as error:
        raise HTTPException(status_code=500, detail="存储路径不在受管目录中") from error
    if not resolved.exists():
        return None
    target = resolved if resolved.is_dir() else resolved.parent
    try:
        target.relative_to(storage_root)
    except ValueError as error:
        raise HTTPException(status_code=500, detail="存储目标不在受管目录中") from error
    if target == storage_root:
        raise HTTPException(status_code=500, detail="拒绝删除存储根目录")
    return target


def _remove_storage_path(path: Path) -> None:
    """仅删除实际存在的受管文件目录。"""

    target = _managed_storage_target(path)
    if target is not None:
        shutil.rmtree(target)


def _try_lock_product_workers(db: Session, product_ids: list[UUID]) -> None:
    """删除前确认没有商品 worker 仍持有同一会话锁。"""

    if db.get_bind().dialect.name != "postgresql":
        return
    for product_id in product_ids:
        lock_key = int.from_bytes(product_id.bytes[:8], byteorder="big", signed=True)
        if not db.scalar(text("SELECT pg_try_advisory_xact_lock(:key)"), {"key": lock_key}):
            raise HTTPException(status_code=409, detail="任务仍在停止中，请稍后再删除")


def _try_lock_import_worker(db: Session, record: ImportRecord) -> None:
    """待处理导入删除前取得与 parse_import 相同的内容锁。"""

    if db.get_bind().dialect.name != "postgresql" or record.status not in {
        "pending", "waiting_rate_limit", "cancelled", "failed",
    }:
        return
    source = Path(record.storage_path)
    if not source.exists():
        return
    digest = import_content_sha256(source)
    lock_key = int.from_bytes(bytes.fromhex(digest[:16]), byteorder="big", signed=True)
    if not db.scalar(text("SELECT pg_try_advisory_xact_lock(:key)"), {"key": lock_key}):
        raise HTTPException(status_code=409, detail="导入任务仍在停止中，请稍后再删除")


def _move_to_tombstone(target: Path | None, deleted_root: Path, name: str) -> Path | None:
    """在同一文件系统中隐藏待删除目录，数据库失败时可原路恢复。"""

    if target is None:
        return None
    deleted_root.mkdir(parents=True, exist_ok=True)
    tombstone = deleted_root / name
    if tombstone.exists():
        raise HTTPException(status_code=409, detail="任务文件正在清理，请稍后再试")
    target.replace(tombstone)
    return tombstone


@router.delete("/batches/{batch_id}", response_model=MessageResponse)
def delete_batch(batch_id: UUID, db: Db, user_id: User) -> MessageResponse:
    """删除非运行批次及其数据库明细和受管文件。"""

    batch = _owned_batch(db, batch_id, user_id, for_update=True)
    products = db.scalars(
        select(ProductRecord)
        .where(ProductRecord.batch_id == batch_id)
        .order_by(ProductRecord.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).all()
    imports = db.scalars(
        select(ImportRecord)
        .where(ImportRecord.batch_id == batch_id)
        .order_by(ImportRecord.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).all()
    active_product_statuses = {
        ProductStatus.QUEUED.value, ProductStatus.COLLECTING.value, ProductStatus.RANKING.value,
        ProductStatus.GENERATING_COPY.value, ProductStatus.GENERATING_IMAGES.value,
        ProductStatus.UPLOADING_ASSETS.value, ProductStatus.EXPORTING.value,
    }
    if any(item.status in active_product_statuses for item in products) or any(
        item.status == "parsing" for item in imports
    ):
        raise HTTPException(status_code=409, detail="批次正在解析或执行，请先取消并等待当前步骤结束")
    _try_lock_product_workers(db, [item.id for item in products])
    for item in imports:
        _try_lock_import_worker(db, item)
    batch_folder = get_settings().storage_root / "batches" / str(batch_id)
    target = _managed_storage_target(batch_folder)
    tombstone = _move_to_tombstone(target, batch_folder.parent / ".deleted", str(batch_id))
    try:
        db.delete(batch)
        db.commit()
    except Exception:
        db.rollback()
        if tombstone and tombstone.exists() and target is not None and not target.exists():
            tombstone.replace(target)
        raise
    if tombstone:
        shutil.rmtree(tombstone, ignore_errors=True)
    return MessageResponse(message="批次及其文件已删除")


@router.get("/batches/{batch_id}", response_model=BatchDetail)
def get_batch(batch_id: UUID, db: Db, user_id: User) -> BatchDetail:
    _owned_batch(db, batch_id, user_id)
    return batch_detail(db, batch_id)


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
    record = ProductRecord(
        id=draft.id, batch_id=batch_id, version=draft.version, status=draft.status.value,
        spu=draft.spu.value, draft=draft.model_dump(mode="json"),
    )
    db.add(record)
    db.flush()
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


@router.patch("/products/{product_id}", response_model=ProductDraft)
def patch_product(product_id: UUID, payload: ProductPatch, db: Db, user_id: User) -> ProductDraft:
    """保存前按批次、商品顺序加锁，运行开始后不再接受新表单版本。"""

    record = _editable_product(db, product_id, user_id, payload.version)
    draft = payload.draft.model_copy(deep=True)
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
        issue for issue in validate_products(batch_drafts, batch.template_key)
        if issue.product_id == draft.id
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


def _import_payload(record: ImportRecord, template_key: str = "amazon-us-v1") -> dict[str, object]:
    """统一导入记录的前端响应，避免详情与列表口径漂移。"""

    return {
        "id": record.id, "status": record.status, "kind": record.kind,
        "filename": record.original_name, "error_code": record.error_code,
        "error_message": record.error_message,
        "summary": _template_import_summary(record.summary or {}, template_key),
        "created_at": record.created_at, "updated_at": record.updated_at,
    }


@router.get("/batches/{batch_id}/imports")
def list_imports(batch_id: UUID, db: Db, user_id: User) -> list[dict[str, object]]:
    """列出批次全部解析任务，供页面持续展示成功、失败和待补字段。"""

    batch = _owned_batch(db, batch_id, user_id)
    records = db.scalars(
        select(ImportRecord).where(ImportRecord.batch_id == batch_id).order_by(ImportRecord.created_at.desc())
    ).all()
    return [_import_payload(record, batch.template_key) for record in records]


@router.get("/batches/{batch_id}/imports/{import_id}")
def get_import(batch_id: UUID, import_id: UUID, db: Db, user_id: User) -> dict[str, object]:
    batch = _owned_batch(db, batch_id, user_id)
    record = db.scalar(select(ImportRecord).where(ImportRecord.id == import_id, ImportRecord.batch_id == batch_id))
    if not record:
        raise HTTPException(status_code=404, detail="导入记录不存在")
    return _import_payload(record, batch.template_key)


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


@router.post("/batches/{batch_id}/bulk-update", response_model=BatchDetail)
def bulk_update(batch_id: UUID, payload: BulkUpdateRequest, db: Db, user_id: User) -> BatchDetail:
    """批量修改先检查全部锁定商品，避免运行中部分行被改写。"""

    batch = _owned_batch(db, batch_id, user_id, for_update=True)
    _require_editable_products(batch, [])
    allowed = {"brand_id", "category_id", "dangerous_goods_code", "size_template_id"}
    if not set(payload.fields) <= allowed:
        raise HTTPException(status_code=422, detail="包含不允许批量修改的字段")
    records = db.scalars(select(ProductRecord).where(
        ProductRecord.batch_id == batch_id, ProductRecord.id.in_(payload.product_ids)
    ).order_by(ProductRecord.id).with_for_update().execution_options(populate_existing=True)).all()
    _require_editable_products(batch, records)
    for record in records:
        draft = product_from_record(record)
        for name, value in payload.fields.items():
            setattr(draft, name, SourceField(value=value, source=FieldSource.MANUAL, confirmed=True))
        draft.version += 1
        record.version = draft.version
        record.draft = draft.model_dump(mode="json")
    db.commit()
    return batch_detail(db, batch_id)


@router.post("/batches/{batch_id}/validate", response_model=ValidationResponse)
def validate_batch(batch_id: UUID, db: Db, user_id: User) -> ValidationResponse:
    batch = _owned_batch(db, batch_id, user_id, for_update=True)
    _require_editable_products(batch, [])
    db.execute(delete(ValidationIssueRecord).where(ValidationIssueRecord.batch_id == batch_id))
    records = db.scalars(
        select(ProductRecord)
        .where(ProductRecord.batch_id == batch_id)
        .order_by(ProductRecord.created_at, ProductRecord.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).all()
    drafts = [product_from_record(record) for record in records]
    issues = validate_products(drafts, batch.template_key)
    for issue in issues:
        db.add(ValidationIssueRecord(
            batch_id=batch_id,
            **issue.model_dump(exclude={"id", "created_at", "spu"}),
        ))
    db.commit()
    blocked = {issue.product_id for issue in issues if issue.level.value == "error"}
    return ValidationResponse(
        valid=not blocked, product_count=len(records),
        sku_count=sum(len(draft.skus) for draft in drafts),
        import_ready_count=len(records) - len(blocked), issues=issues,
    )


@router.post("/batches/{batch_id}/run", response_model=MessageResponse, status_code=202)
def run_batch(batch_id: UUID, payload: BatchRunRequest, db: Db, user_id: User) -> MessageResponse:
    """运行请求持锁固化最后保存的表单，再提交状态并派发队列消息。"""

    batch = _owned_batch(db, batch_id, user_id, for_update=True)
    _require_editable_products(batch, [])
    imports = db.scalars(
        select(ImportRecord)
        .where(ImportRecord.batch_id == batch_id)
        .order_by(ImportRecord.created_at, ImportRecord.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).all()
    incomplete_imports = [item for item in imports if item.status not in {"completed", "cancelled"}]
    if incomplete_imports:
        failed_count = sum(item.status == "failed" for item in incomplete_imports)
        detail = (
            f"仍有 {failed_count} 个导入失败，请删除失败记录或重新上传后再运行"
            if failed_count else "仍有导入文件正在解析或等待重试，请等待全部完成后再运行"
        )
        raise HTTPException(status_code=409, detail=detail)
    records = db.scalars(select(ProductRecord).where(
        ProductRecord.batch_id == batch_id,
    ).order_by(ProductRecord.created_at, ProductRecord.id).with_for_update().execution_options(populate_existing=True)).all()
    if not records or any(record.status != ProductStatus.READY.value for record in records):
        raise HTTPException(status_code=422, detail="所有商品必须先通过校验并确认")
    run_issues = validate_products([product_from_record(record) for record in records], batch.template_key)
    if any(issue.level.value == "error" for issue in run_issues):
        raise HTTPException(
            status_code=422,
            detail=[issue.model_dump(mode="json") for issue in run_issues],
        )
    for record in records:
        _snapshot_generation_inputs(batch, product_from_record(record))
    dispatches = []
    for record in records:
        record.status = ProductStatus.QUEUED.value
        draft = product_from_record(record)
        draft.status = ProductStatus.QUEUED
        draft.last_error = None
        record.draft = draft.model_dump(mode="json")
        dispatches.append((record.id, prepare_product_dispatch(record, new_run=True)))
    batch.cancel_requested_at = None
    batch.status = BatchStatus.QUEUED.value
    db.commit()
    for identifier, token in dispatches:
        publish_product_dispatch(identifier, token)
    return MessageResponse(message="批次已进入队列")


@router.post("/products/{product_id}/retry", response_model=MessageResponse, status_code=202)
def retry_product(product_id: UUID, db: Db, user_id: User) -> MessageResponse:
    """重试仍使用确认版本；用户保存过新版本时在入队前刷新输入快照。"""

    reference = db.get(ProductRecord, product_id)
    if not reference:
        raise HTTPException(status_code=404, detail="商品不存在")
    # 重试不写批次；只读鉴权后仅锁目标商品，避免与 worker 的商品写锁形成反向等待。
    batch = _owned_batch(db, reference.batch_id, user_id)
    if getattr(batch, "cancel_requested_at", None) is not None:
        raise HTTPException(status_code=409, detail="批次已取消，不能重新入队")
    record = db.scalar(select(ProductRecord).where(
        ProductRecord.id == product_id,
    ).with_for_update().execution_options(populate_existing=True))
    if not record:
        raise HTTPException(status_code=404, detail="商品不存在")
    if record.status == ProductStatus.QUEUED.value:
        # 首个请求已提交但客户端未收到响应时，重放同一命令不再投递第二条消息。
        return MessageResponse(message="商品已在队列中")
    # 自动重试必须有上限，但用户点击重试代表新一轮请求。旧阶段的 attempt
    # 只用于审计，不能永久锁死模型渠道恢复后的人工重试。
    try:
        ensure_product_transition(ProductStatus(record.status), ProductStatus.QUEUED)
    except ValueError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    draft = product_from_record(record)
    failed_image_step = db.scalar(select(PipelineStepRecord).where(
        PipelineStepRecord.product_id == product_id,
        PipelineStepRecord.name == "generate_images",
    ).order_by(PipelineStepRecord.created_at.desc()).limit(1))
    scope = _reference_retry_scope(record, failed_image_step)
    if scope:
        record.stage_snapshot = {
            **(record.stage_snapshot or {}), "reference_retry_scope": scope,
        }
    _snapshot_generation_inputs(batch, draft)
    record.status = ProductStatus.QUEUED.value
    draft.status = ProductStatus.QUEUED
    draft.last_error = None
    record.draft = draft.model_dump(mode="json")
    token = prepare_product_dispatch(record, new_run=True)
    db.commit()
    publish_product_dispatch(product_id, token)
    return MessageResponse(message="商品已重新入队")


@router.post("/batches/{batch_id}/cancel", response_model=MessageResponse)
def cancel_batch(batch_id: UUID, db: Db, user_id: User) -> MessageResponse:
    """按运行/编辑相同的锁顺序记录取消，避免 worker 旧快照覆盖取消状态。"""

    batch = _owned_batch(db, batch_id, user_id, for_update=True)
    records = db.scalars(
        select(ProductRecord)
        .where(ProductRecord.batch_id == batch_id)
        .order_by(ProductRecord.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).all()
    if getattr(batch, "cancel_requested_at", None) is not None:
        return MessageResponse(message="批次已取消")
    terminal_success = {
        ProductStatus.COMPLETED.value, ProductStatus.COMPLETED_WITH_BLOCKERS.value,
    }
    terminal = {
        *terminal_success, ProductStatus.FAILED.value, ProductStatus.CANCELLED.value,
    }
    active_tasks = [item for item in db.scalars(select(ImageGenerationTaskRecord).where(
        ImageGenerationTaskRecord.product_id.in_([record.id for record in records]),
        ImageGenerationTaskRecord.status.in_(("blocked", "queued", "waiting_slot", "running", "review_pending")),
    ).order_by(ImageGenerationTaskRecord.product_id, ImageGenerationTaskRecord.position).with_for_update()).all()
                    if isinstance(item, ImageGenerationTaskRecord)]
    if records and all(record.status in terminal for record in records) and not active_tasks:
        raise HTTPException(status_code=409, detail="批次已结束，不能取消")
    active_tasks_by_product: dict[UUID, list[ImageGenerationTaskRecord]] = {}
    for image_task in active_tasks:
        active_tasks_by_product.setdefault(image_task.product_id, []).append(image_task)
    now = _utc_now()
    batch.cancel_requested_at = now
    batch.status = BatchStatus.CANCELLED.value
    for record in records:
        draft = product_from_record(record)
        active_image_tasks = active_tasks_by_product.get(record.id, [])
        cancellation_messages = {"任务已取消", "图片任务已取消", "批次已取消"}
        cancellation_like_failure = (
            record.status == ProductStatus.FAILED.value
            and (draft.last_error or "").strip() in cancellation_messages
        )
        should_cancel_product = record.status not in terminal_success and (
            record.status != ProductStatus.FAILED.value
            or bool(active_image_tasks)
            or cancellation_like_failure
        )
        if should_cancel_product:
            record.status = ProductStatus.CANCELLED.value
            draft.status = ProductStatus.CANCELLED
            draft.last_error = "批次已取消"
            record.draft = draft.model_dump(mode="json")
            record.dispatch_token = None
            record.dispatch_expires_at = None
            record.stage_snapshot = {
                **(getattr(record, "stage_snapshot", None) or {}),
                "state": "cancelled", "stage": "cancelled",
                "last_error": "批次已取消", "updated_at": now.isoformat(),
            }
        for image_task in active_image_tasks:
            image_task.status = "cancelled"
            image_task.dispatch_token = None
            image_task.manual_retry = False
            image_task.error_message = "批次已取消"
            image_task.progress = {
                **(image_task.progress or {}), "state": "cancelled",
                "message": "批次已取消", "updated_at": now.isoformat(),
            }
        steps = [item for item in db.scalars(select(PipelineStepRecord).where(
            PipelineStepRecord.product_id == record.id,
            PipelineStepRecord.status.in_(("pending", "running")),
        ).with_for_update()).all() if isinstance(item, PipelineStepRecord)]
        for step in steps:
            step.status = "cancelled"
            step.finished_at = now
            step.error_code = "TASK_CANCELLED"
            step.error_message = "批次已取消"
            attempts = [item for item in db.scalars(select(JobAttemptRecord).where(
                JobAttemptRecord.step_id == step.id,
                JobAttemptRecord.status.in_(("running", "waiting_rate_limit", "waiting_children")),
            ).with_for_update()).all() if isinstance(item, JobAttemptRecord)]
            for attempt in attempts:
                attempt.status = "cancelled"
                attempt.lease_expires_at = None
                attempt.error = {"type": "TASK_CANCELLED", "message": "批次已取消"}
    db.commit()
    return MessageResponse(message="批次已取消；在途与延迟任务将停止")


@router.post("/maintenance/recover", response_model=MessageResponse, status_code=202)
def recover_jobs(user_id: User) -> MessageResponse:
    """手动触发数据库恢复扫描，适用于 Redis 清空或 worker 重启后。"""

    recover_stale_jobs.send()
    return MessageResponse(message="恢复扫描已进入维护队列")


@router.get("/batches/{batch_id}/events")
async def batch_events(batch_id: UUID, db: Db, user_id: User) -> StreamingResponse:
    _owned_batch(db, batch_id, user_id)
    db.rollback()

    async def events():
        last_payload = ""
        while True:
            try:
                db.expire_all()
                detail = batch_detail(db, batch_id)
                payload = detail.model_dump_json()
            finally:
                # 长连接等待期间释放只读事务，避免占满数据库连接池。
                db.rollback()
            if payload != last_payload:
                yield f"event: batch\ndata: {payload}\n\n"
                last_payload = payload
            if detail.status in {BatchStatus.COMPLETED, BatchStatus.COMPLETED_WITH_BLOCKERS, BatchStatus.CANCELLED, BatchStatus.FAILED}:
                break
            await asyncio.sleep(1)

    return StreamingResponse(events(), media_type="text/event-stream")


def _artifact_matches_template(record: ArtifactRecord, template_key: str) -> bool:
    if template_key == "douyin-miaoshou-v1":
        return (
            record.kind in {"batch_full_draft", "batch_import_ready"}
            and Path(record.filename).suffix.lower() == ".xlsx"
            and Path(record.storage_path).suffix.lower() == ".xlsx"
        )
    if template_key == "amazon-us-v1":
        if record.kind in {"batch_full_draft", "batch_import_ready"}:
            return (
                Path(record.filename).suffix.lower() == ".xlsx"
                and Path(record.storage_path).suffix.lower() == ".xlsx"
            )
        return True
    return False


@router.get("/batches/{batch_id}/artifacts")
def list_artifacts(batch_id: UUID, db: Db, user_id: User) -> list[dict[str, object]]:
    batch = _owned_batch(db, batch_id, user_id)
    kinds = (
        {"batch_full_draft", "batch_import_ready"}
        if batch.template_key == "douyin-miaoshou-v1"
        else {"batch_full_draft", "optimized_copy"}
    )
    records = db.scalars(select(ArtifactRecord).where(
        ArtifactRecord.batch_id == batch_id,
        ArtifactRecord.kind.in_(kinds),
    )).all()
    return [
        {"id": item.id, "kind": item.kind, "filename": item.filename, "product_id": item.product_id}
        for item in records if _artifact_matches_template(item, batch.template_key)
    ]


@router.get("/artifacts/{artifact_id}/download")
def download_artifact(artifact_id: UUID, db: Db, user_id: User) -> FileResponse:
    record = db.get(ArtifactRecord, artifact_id)
    if not record:
        raise HTTPException(status_code=404, detail="产物不存在")
    if record.batch_id:
        batch = _owned_batch(db, record.batch_id, user_id)
        if not _artifact_matches_template(record, batch.template_key):
            raise HTTPException(status_code=404, detail="当前模板不提供该产物")
    path = Path(record.storage_path).resolve()
    storage = get_settings().storage_root.resolve()
    try:
        path.relative_to(storage)
    except ValueError as error:
        raise HTTPException(status_code=403, detail="产物路径非法") from error
    if not path.is_file():
        raise HTTPException(status_code=404, detail="产物文件不存在")
    return FileResponse(path, media_type=record.mime_type, filename=record.filename)


@router.get("/artifacts/{artifact_id}/preview")
def preview_artifact(artifact_id: UUID, db: Db, user_id: User) -> dict[str, object]:
    """把 Excel/JSON/TXT 产物转换为受限的在线预览数据。"""

    record = db.get(ArtifactRecord, artifact_id)
    if not record:
        raise HTTPException(status_code=404, detail="产物不存在")
    if record.batch_id:
        batch = _owned_batch(db, record.batch_id, user_id)
        if not _artifact_matches_template(record, batch.template_key):
            raise HTTPException(status_code=404, detail="当前模板不提供该产物")
    path = Path(record.storage_path).resolve()
    storage = get_settings().storage_root.resolve()
    try:
        path.relative_to(storage)
    except ValueError as error:
        raise HTTPException(status_code=403, detail="产物路径非法") from error
    if not path.is_file():
        raise HTTPException(status_code=404, detail="产物文件不存在")
    if path.suffix.lower() == ".xlsx":
        from openpyxl import load_workbook

        workbook = load_workbook(path, read_only=True, data_only=True)
        sheet = workbook.active
        sheet_name = sheet.title
        truncated = sheet.max_row > 52 or sheet.max_column > 30
        rows = [
            [cell.value for cell in row[:30]]
            for row in sheet.iter_rows(min_row=1, max_row=min(sheet.max_row, 52))
        ]
        workbook.close()
        return {"type": "table", "sheet": sheet_name, "rows": rows, "truncated": truncated}
    if path.suffix.lower() == ".json":
        return {"type": "json", "value": json.loads(path.read_text(encoding="utf-8-sig"))}
    if path.suffix.lower() in {".txt", ".md", ".csv"}:
        return {"type": "text", "value": path.read_text(encoding="utf-8-sig", errors="replace")[:100000]}
    raise HTTPException(status_code=415, detail=f"暂不支持在线预览 {guess_type(path.name)[0] or path.suffix} 文件")


@router.get("/assets/{asset_id}/preview")
def preview_asset(
    asset_id: UUID, db: Db, user_id: User, download: bool = Query(False),
) -> FileResponse:
    """预览私有原始图片；先沿商品和批次链路校验所有权。"""

    record = db.get(AssetRecord, asset_id)
    if not record:
        raise HTTPException(status_code=404, detail="图片不存在")
    product = db.get(ProductRecord, record.product_id)
    if not product:
        raise HTTPException(status_code=404, detail="商品不存在")
    _owned_batch(db, product.batch_id, user_id)
    path = Path(record.storage_path).resolve()
    storage = get_settings().storage_root.resolve()
    try:
        path.relative_to(storage)
    except ValueError as error:
        raise HTTPException(status_code=403, detail="图片路径非法") from error
    return FileResponse(path, media_type=record.mime_type, filename=path.name if download else None)


@router.get("/batches/{batch_id}/generated-images", response_model=GeneratedImagesResponse)
def list_generated_images(batch_id: UUID, db: Db, user_id: User) -> dict[str, object]:
    """按稳定槽位顺序返回生成图片及其策略元数据，不暴露本机文件路径。"""

    batch = _owned_batch(db, batch_id, user_id)
    from app.generation.profiles import image_profile

    profile = image_profile(batch.template_key, batch.image_text_language)
    records = db.scalars(
        select(AssetRecord).join(ProductRecord).where(
            ProductRecord.batch_id == batch_id,
            AssetRecord.role.in_({"detail", "generated_main_plain", "generated_main_text"}),
        ).order_by(ProductRecord.created_at, AssetRecord.position)
    ).all()
    generated = [
        item for item in records
        if item.origin == "generated" or Path(item.storage_path).parent.name == "images"
    ]
    products = db.scalars(select(ProductRecord).where(ProductRecord.batch_id == batch_id).order_by(ProductRecord.created_at)).all()
    product_ids = [item.id for item in products]
    task_records = db.scalars(select(ImageGenerationTaskRecord).where(
        ImageGenerationTaskRecord.product_id.in_(product_ids or [UUID(int=0)]),
    )).all()
    task_by_product_slot = {
        (item.product_id, item.slot): item for item in task_records
        if isinstance(item, ImageGenerationTaskRecord)
    }
    by_product: dict[UUID, list[AssetRecord]] = {}
    for item in generated:
        by_product.setdefault(item.product_id, []).append(item)

    product_payloads: list[dict[str, object]] = []
    for product in products:
        product_profile = profile
        product_records = by_product.get(product.id, [])
        manifest_profile_found = False
        manifest_path = get_settings().storage_root / "batches" / str(batch_id) / "pipeline" / "products" / str(product.id) / "manifests" / "generate_images.json"
        if manifest_path.is_file():
            try:
                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
                slots = list((manifest.get("data") or {}).get("slots") or [])
                if not slots:
                    slots = [
                        str(item.get("slot")) for item in (manifest.get("data") or {}).get("images", [])
                        if isinstance(item, dict) and item.get("slot")
                    ]
                if slots:
                    # 旧中文 Amazon 批次可能保存六图，按实际任务清单保留预览。
                    known = {item.slot: item for item in image_profile("douyin-miaoshou-v1", "zh-CN").slots}
                    known.update({item.slot: item for item in profile.slots})
                    if len(set(slots)) != len(slots) or any(slot not in known for slot in slots):
                        raise ValueError("UNKNOWN_HISTORICAL_IMAGE_SLOTS")
                    strategy_version = str((manifest.get("data") or {}).get("image_strategy") or (
                        profile.version if slots == [item.slot for item in profile.slots] else "historical"
                    ))
                    product_profile = type(profile)(
                        key="historical", version=strategy_version,
                        slots=tuple(replace(known[slot], order=index + 1) for index, slot in enumerate(slots)),
                    )
                manifest_profile_found = bool(slots)
            except (OSError, ValueError, TypeError):
                pass
        if not manifest_profile_found and product_records and all(item.origin != "generated" for item in product_records):
            legacy_slots = tuple(item for item in profile.slots if item.kind == "detail")
            legacy_names = {item.slot for item in legacy_slots}
            actual_names = {item.slot or Path(item.storage_path).stem for item in product_records}
            if legacy_slots and actual_names.issubset(legacy_names):
                product_profile = type(profile)(
                    key="historical", version="legacy-four-v1", slots=legacy_slots,
                )
        specs = {item.slot: item for item in product_profile.slots}
        latest: dict[str, AssetRecord] = {}
        for item in sorted(product_records, key=lambda value: (value.position, str(value.id))):
            slot = item.slot or Path(item.storage_path).stem
            latest[slot] = item
        images = [{
            "id": item.id, "product_id": item.product_id,
            "filename": Path(item.storage_path).name,
            "slot": item.slot or Path(item.storage_path).stem,
            "order": specs.get(item.slot or Path(item.storage_path).stem).order if (item.slot or Path(item.storage_path).stem) in specs else 999,
            "usage": specs.get(item.slot or Path(item.storage_path).stem).usage if (item.slot or Path(item.storage_path).stem) in specs else "生成图片",
            "label": specs.get(item.slot or Path(item.storage_path).stem).label if (item.slot or Path(item.storage_path).stem) in specs else (item.slot or Path(item.storage_path).stem),
            "expected_count": product_profile.expected_count,
            "strategy_version": product_profile.version,
            "status": "uploaded" if item.public_verified and item.public_url else "generated",
            "preview_url": f"/api/v1/assets/{item.id}/preview?v={getattr(item, 'sha256', '') or ''}",
            "download_url": f"/api/v1/assets/{item.id}/preview?download=true&v={getattr(item, 'sha256', '') or ''}",
            "copy_url": item.public_url if item.public_verified and item.public_url else f"/api/v1/assets/{item.id}/preview?v={getattr(item, 'sha256', '') or ''}",
            "address_type": "public" if item.public_verified and item.public_url else "local",
        } for item in sorted(latest.values(), key=lambda value: (
            specs.get(value.slot or Path(value.storage_path).stem).order if (value.slot or Path(value.storage_path).stem) in specs else 999,
            value.position,
        ))]
        product_payloads.append({
            "product_id": product.id,
            "expected_count": product_profile.expected_count,
            "strategy_version": product_profile.version,
            "slots": [{
                "slot": item.slot, "order": item.order, "label": item.label,
                "usage": item.usage, "width": item.output_size[0], "height": item.output_size[1],
                "task_status": getattr(task_by_product_slot.get((product.id, item.slot)), "status", "pending"),
                "error_message": getattr(task_by_product_slot.get((product.id, item.slot)), "error_message", None),
                "attempt": getattr(task_by_product_slot.get((product.id, item.slot)), "attempt", 0),
                "manual_retry": getattr(task_by_product_slot.get((product.id, item.slot)), "manual_retry", False),
                "progress": getattr(task_by_product_slot.get((product.id, item.slot)), "progress", None),
                "subject_review": (
                    (getattr(task_by_product_slot.get((product.id, item.slot)), "result", None) or {}).get("subject_review")
                    or (getattr(task_by_product_slot.get((product.id, item.slot)), "result", None) or {}).get("subject_review_audit")
                ),
            } for item in product_profile.slots],
            "images": images,
        })
    return {"products": product_payloads}


@router.post(
    "/products/{product_id}/generated-images/{slot}/retry",
    response_model=MessageResponse,
    status_code=202,
)
def retry_generated_image(product_id: UUID, slot: str, db: Db, user_id: User) -> MessageResponse:
    """Retry one slot; a failed image stage resumes only unfinished slots at or after it."""

    reference = db.get(ProductRecord, product_id)
    if reference is None:
        raise HTTPException(status_code=404, detail="商品不存在")
    batch = _owned_batch(db, reference.batch_id, user_id, for_update=True)
    if getattr(batch, "cancel_requested_at", None) is not None:
        raise HTTPException(status_code=409, detail="批次已取消，不能重试图片")
    product = db.scalar(select(ProductRecord).where(
        ProductRecord.id == product_id,
    ).with_for_update().execution_options(populate_existing=True))
    if product is None:
        raise HTTPException(status_code=404, detail="商品不存在")
    if product.status in _ACTIVE_PRODUCT_STATUSES:
        raise HTTPException(status_code=409, detail="商品仍在执行，请等待当前图片任务结束后再单图重试")
    step = db.scalar(select(PipelineStepRecord).where(
        PipelineStepRecord.product_id == product_id,
        PipelineStepRecord.name == "generate_images",
    ).order_by(PipelineStepRecord.attempt.desc()).limit(1).with_for_update())
    if step is None:
        raise HTTPException(status_code=409, detail="商品尚无可重试的图片生成任务")
    task = db.scalar(select(ImageGenerationTaskRecord).where(
        ImageGenerationTaskRecord.product_id == product_id,
        ImageGenerationTaskRecord.step_id == step.id,
        ImageGenerationTaskRecord.slot == slot,
    ).with_for_update())
    if task is None:
        raise HTTPException(status_code=404, detail="图片槽位不存在")
    if task.status in {"queued", "waiting_slot", "running"}:
        raise HTTPException(status_code=409, detail="该图片槽位已在队列中或正在生成")
    if (
        product.status == ProductStatus.FAILED.value and task.status in {"failed", "cancelled"}
        and _reference_retry_scope(product, step)
    ):
        retry_product(product_id, db, user_id)
        return MessageResponse(message="参考图准备失败，已重新入队修复候选或参考图；成功图片保留")
    resume_failed_stage = (
        product.status == ProductStatus.FAILED.value
        and step.status == "failed"
        and task.status in {"failed", "cancelled"}
    )
    now = _utc_now()
    if resume_failed_stage:
        tasks = db.scalars(select(ImageGenerationTaskRecord).where(
            ImageGenerationTaskRecord.step_id == step.id,
        ).order_by(ImageGenerationTaskRecord.position).with_for_update()).all()
        for sibling in tasks:
            if (
                sibling.position > task.position
                and sibling.status == "cancelled"
                and sibling.error_message == "同商品其他图片槽位失败，已停止后续生成"
            ):
                sibling.status = "blocked"
                sibling.dispatch_token = None
                sibling.error_message = None
                sibling.progress = None
        step.attempt += 1
        step.status = "running"
        step.started_at = now
        step.finished_at = None
        step.duration_seconds = None
        step.error_code = None
        step.error_message = None
        db.add(JobAttemptRecord(
            step_id=step.id, attempt=step.attempt, status="waiting_children",
            lease_expires_at=None,
        ))
        product.status = ProductStatus.GENERATING_IMAGES.value
        draft = product_from_record(product)
        draft.status = ProductStatus.GENERATING_IMAGES
        draft.last_error = None
        product.draft = draft.model_dump(mode="json")
        product.stage_snapshot = {
            **(product.stage_snapshot or {}), "stage": "generate_images",
            "state": "queued_slots", "current_image_slot": task.slot,
            "completed_image_slots": sum(item.status == "succeeded" for item in tasks),
            "total_image_slots": len(tasks), "updated_at": now.isoformat(),
        }
        batch.status = BatchStatus.RUNNING.value
    task.status = "queued"
    task.manual_retry = True
    task.dispatch_token = uuid4().hex
    task.error_message = None
    task.progress = {
        "state": "queued", "resume_pipeline_after_retry": resume_failed_stage,
        "updated_at": now.isoformat(),
    }
    token = task.dispatch_token
    task_id = str(task.id)
    db.commit()
    run_image_generation_slot.send(task_id, token)
    return MessageResponse(message=(
        "失败图片已重新入队；成功后将从后续未完成槽位继续"
        if resume_failed_stage else "图片已单独重新入队；完成后不会自动重建 XLSX"
    ))


@router.post(
    "/products/{product_id}/generated-images/subject-review/approve",
    response_model=MessageResponse,
    status_code=202,
)
def approve_generated_subject_review(product_id: UUID, db: Db, user_id: User) -> MessageResponse:
    """Allow a human to approve uncertain/unavailable review results and resume the pipeline."""

    reference = db.get(ProductRecord, product_id)
    if reference is None:
        raise HTTPException(status_code=404, detail="商品不存在")
    batch = _owned_batch(db, reference.batch_id, user_id, for_update=True)
    if getattr(batch, "cancel_requested_at", None) is not None:
        raise HTTPException(status_code=409, detail="批次已取消，不能人工放行主体复核")
    product = db.scalar(select(ProductRecord).where(
        ProductRecord.id == product_id,
    ).with_for_update().execution_options(populate_existing=True))
    if product is None:
        raise HTTPException(status_code=404, detail="商品不存在")
    if product.status in _ACTIVE_PRODUCT_STATUSES:
        raise HTTPException(status_code=409, detail="商品仍在执行，不能人工放行主体复核")
    step = db.scalar(select(PipelineStepRecord).where(
        PipelineStepRecord.product_id == product_id,
        PipelineStepRecord.name == "generate_images",
    ).order_by(PipelineStepRecord.attempt.desc()).limit(1).with_for_update())
    if step is None:
        raise HTTPException(status_code=409, detail="商品尚无图片生成阶段")
    tasks = db.scalars(select(ImageGenerationTaskRecord).where(
        ImageGenerationTaskRecord.product_id == product_id,
        ImageGenerationTaskRecord.step_id == step.id,
    ).order_by(ImageGenerationTaskRecord.position).with_for_update()).all()
    try:
        resumed = approve_product_generated_subjects(db, product, step, tasks, user_id)
    except ValueError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    if not resumed:
        raise HTTPException(status_code=409, detail="人工确认后图片阶段仍未满足继续条件")
    refresh_batch_status(db, batch.id)
    db.commit()
    dispatch_queued_product(product.id)
    return MessageResponse(message="已记录人工主体确认，商品将从后续阶段继续执行")


@router.post("/batches/{batch_id}/refresh-export", response_model=MessageResponse)
def refresh_batch_export(batch_id: UUID, db: Db, user_id: User) -> MessageResponse:
    """显式使用当前资产与表单快照重建批次 XLSX。"""

    batch = _owned_batch(db, batch_id, user_id, for_update=True)
    products = db.scalars(select(ProductRecord).where(
        ProductRecord.batch_id == batch_id,
    ).order_by(ProductRecord.id).with_for_update()).all()
    terminal_products = {
        ProductStatus.COMPLETED.value, ProductStatus.COMPLETED_WITH_BLOCKERS.value,
        ProductStatus.FAILED.value, ProductStatus.CANCELLED.value,
    }
    if not products or any(item.status not in terminal_products for item in products):
        raise HTTPException(status_code=409, detail="批次仍有商品在执行，暂时不能刷新 XLSX")
    tasks = db.scalars(select(ImageGenerationTaskRecord).join(ProductRecord).where(
        ProductRecord.batch_id == batch_id,
    ).with_for_update()).all()
    if any(item.status not in {"succeeded", "failed", "cancelled"} for item in tasks):
        raise HTTPException(status_code=409, detail="仍有图片槽位待处理，暂时不能刷新 XLSX")
    if batch.template_key not in {"amazon-us-v1", "douyin-miaoshou-v1"}:
        raise HTTPException(status_code=404, detail="当前模板不生成 Excel")
    finalize_batch_if_terminal(db, batch_id)
    db.commit()
    return MessageResponse(message="已按当前图片与商品数据重新生成最新 XLSX")


def _batch_artifact_response(db: Session, batch_id: UUID, kind: str, user_id: str) -> FileResponse:
    batch = _owned_batch(db, batch_id, user_id)
    record = db.scalar(select(ArtifactRecord).where(
        ArtifactRecord.batch_id == batch_id, ArtifactRecord.kind == kind,
    ))
    if not record or not _artifact_matches_template(record, batch.template_key) or not Path(record.storage_path).is_file():
        raise HTTPException(status_code=404, detail="批次结果尚未生成")
    return FileResponse(Path(record.storage_path), media_type=record.mime_type, filename=record.filename)


@router.get("/batches/{batch_id}/result.xlsx")
def download_batch_result(batch_id: UUID, db: Db, user_id: User) -> FileResponse:
    batch = _owned_batch(db, batch_id, user_id)
    if batch.template_key not in {"amazon-us-v1", "douyin-miaoshou-v1"}:
        raise HTTPException(status_code=404, detail="当前模板不生成 Excel")
    return _batch_artifact_response(db, batch_id, "batch_full_draft", user_id)


@router.get("/batches/{batch_id}/validated-result.xlsx")
def download_validated_batch_result(batch_id: UUID, db: Db, user_id: User) -> FileResponse:
    batch = _owned_batch(db, batch_id, user_id)
    if batch.template_key not in {"amazon-us-v1", "douyin-miaoshou-v1"}:
        raise HTTPException(status_code=404, detail="当前模板不生成 Excel")
    return _batch_artifact_response(db, batch_id, "batch_import_ready", user_id)


@router.get("/batches/{batch_id}/blockers")
def list_batch_blockers(batch_id: UUID, db: Db, user_id: User) -> list[dict[str, object]]:
    _owned_batch(db, batch_id, user_id)
    records = db.scalars(select(ValidationIssueRecord).where(
        ValidationIssueRecord.batch_id == batch_id,
        ValidationIssueRecord.level == "error",
    ).order_by(ValidationIssueRecord.excel_row, ValidationIssueRecord.created_at)).all()
    return [{
        "id": item.id, "code": item.code, "message": item.message,
        "product_id": item.product_id, "sku": item.sku, "field": item.field,
        "excel_row": item.excel_row,
    } for item in records]


@router.get("/products/{product_id}/optimized-copy.txt")
def download_optimized_copy(product_id: UUID, db: Db, user_id: User) -> FileResponse:
    product = db.get(ProductRecord, product_id)
    if not product:
        raise HTTPException(status_code=404, detail="商品不存在")
    batch = _owned_batch(db, product.batch_id, user_id)
    if batch.template_key != "amazon-us-v1":
        raise HTTPException(status_code=404, detail="妙手模板不生成优化文案")
    record = db.scalar(select(ArtifactRecord).where(
        ArtifactRecord.product_id == product_id, ArtifactRecord.kind == "optimized_copy",
    ))
    if not record:
        raise HTTPException(status_code=404, detail="优化文案尚未生成")
    return FileResponse(Path(record.storage_path), media_type="text/plain", filename=record.filename)


@router.post("/single-image-jobs", response_model=SingleImageJobResponse, status_code=202)
def create_single_image_job(
    db: Db, user_id: User, image: UploadFile = File(...),
    product_source: ProductSourceKind = Form(ProductSourceKind.AMAZON),
    image_text_language: ImageTextLanguage = Form(ImageTextLanguage.EN),
    product_title: str = Form(""), product_name: str = Form(""), product_info: str = Form(""),
    upload_to_oss: bool = Form(False),
) -> SingleImageJobResponse:
    """校验并保存一张商品图，随后把耗时流程投入 worker。"""

    settings = get_settings()
    product_title = product_title.strip()
    product_name = product_name.strip()
    product_info = product_info.strip()
    suffix = Path(image.filename or "upload").suffix.lower()
    if suffix not in {".jpg", ".jpeg", ".png", ".webp"}:
        raise HTTPException(status_code=422, detail="仅支持 JPG、JPEG、PNG 或 WebP")
    if image.content_type and image.content_type not in {"image/jpeg", "image/png", "image/webp", "application/octet-stream"}:
        raise HTTPException(status_code=422, detail="上传文件的 MIME 类型不是受支持的图片")
    payload = image.file.read(settings.max_upload_bytes + 1)
    if not payload or len(payload) > settings.max_upload_bytes:
        raise HTTPException(status_code=422, detail="图片为空或超过上传大小限制")
    job_id = uuid4()
    folder = settings.storage_root / "single-image" / str(job_id) / "input"
    folder.mkdir(parents=True, exist_ok=False)
    path = folder / f"source{suffix}"
    path.write_bytes(payload)
    try:
        with Image.open(path) as decoded:
            decoded.verify()
        with Image.open(path) as decoded:
            width, height = decoded.size
            actual_mime = Image.MIME.get(decoded.format or "")
        if width <= 0 or height <= 0 or width * height > settings.max_image_pixels:
            raise ValueError("图片像素尺寸无效或过大")
        if actual_mime not in {"image/jpeg", "image/png", "image/webp"}:
            raise ValueError("图片内容类型不受支持")
    except (UnidentifiedImageError, OSError, ValueError) as error:
        shutil.rmtree(folder.parent, ignore_errors=True)
        raise HTTPException(status_code=422, detail=f"图片无法解码：{error}") from error
    job = SingleImageJobRecord(
        id=job_id, owner_id=user_id, status="queued",
        product_source=product_source.value, image_text_language=image_text_language.value,
        input_product_title=product_title or None, input_product_name=product_name or None,
        input_product_info=product_info or None, upload_to_oss=upload_to_oss,
        input_path=str(path.resolve()), input_filename=image.filename or path.name,
        input_mime_type=actual_mime or image.content_type or "application/octet-stream",
        stage_snapshot={"stage": "queued", "progress": 0}, result={},
    )
    db.add(job)
    db.flush()
    db.add(ManagedFileRecord(
        owner_id=user_id, single_image_job_id=job.id, kind="input",
        storage_path=str(path.resolve()), filename=image.filename or path.name,
        mime_type=job.input_mime_type, size_bytes=len(payload),
        sha256=hashlib.sha256(payload).hexdigest(),
    ))
    db.commit()
    run_single_image_job.send(str(job.id))
    return _single_job_response(db, job)


@router.get("/single-image-jobs/{job_id}", response_model=SingleImageJobResponse)
def get_single_image_job(job_id: UUID, db: Db, user_id: User) -> SingleImageJobResponse:
    return _single_job_response(db, _owned_single_job(db, job_id, user_id))


@router.delete("/single-image-jobs/{job_id}", response_model=MessageResponse)
def delete_single_image_job(job_id: UUID, db: Db, user_id: User) -> MessageResponse:
    """删除已结束的单图任务及其本地产物。"""

    job = _owned_single_job(db, job_id, user_id, for_update=True)
    if job.status not in {"completed", "partial", "failed", "cancelled"}:
        raise HTTPException(status_code=409, detail="进行中的任务请先取消后再删除")

    # worker 使用同一 job UUID 的 session advisory lock。事务锁获取失败说明 worker
    # 仍可能在外部调用返回后写文件，必须等待它确认取消后才能删除目录。
    bind = db.get_bind()
    if bind.dialect.name == "postgresql":
        lock_key = int.from_bytes(job.id.bytes[:8], byteorder="big", signed=True)
        if not db.scalar(text("SELECT pg_try_advisory_xact_lock(:key)"), {"key": lock_key}):
            raise HTTPException(status_code=409, detail="任务仍在停止中，请稍后再删除")

    storage_root = get_settings().storage_root.resolve()
    single_image_root = (storage_root / "single-image").resolve()
    task_dir = (single_image_root / str(job.id)).resolve()
    try:
        single_image_root.relative_to(storage_root)
        task_dir.relative_to(single_image_root)
        Path(job.input_path).resolve().relative_to(task_dir)
    except ValueError as error:
        raise HTTPException(status_code=500, detail="单图任务存储路径不在受管目录中") from error

    # 先在同一文件系统内原子移走任务目录。数据库提交失败时可以恢复；提交成功后
    # 即使 Windows 暂时占用缩略图，清理失败也不会造成接口的半成功状态。
    tombstone: Path | None = None
    if task_dir.exists():
        deleted_root = single_image_root / ".deleted"
        deleted_root.mkdir(parents=True, exist_ok=True)
        tombstone = deleted_root / str(job.id)
        if tombstone.exists():
            raise HTTPException(status_code=409, detail="任务文件正在清理，请稍后再试")
        task_dir.replace(tombstone)
    try:
        db.execute(delete(ManagedFileRecord).where(ManagedFileRecord.single_image_job_id == job.id))
        db.delete(job)
        db.commit()
    except Exception:
        db.rollback()
        if tombstone and tombstone.exists() and not task_dir.exists():
            tombstone.replace(task_dir)
        raise
    if tombstone:
        shutil.rmtree(tombstone, ignore_errors=True)
    return MessageResponse(message="任务已删除")


@router.get("/single-image-jobs/{job_id}/events")
async def single_image_events(job_id: UUID, db: Db, user_id: User) -> StreamingResponse:
    _owned_single_job(db, job_id, user_id)

    async def events():
        while True:
            db.expire_all()
            job = _owned_single_job(db, job_id, user_id)
            payload = _single_job_response(db, job).model_dump(mode="json")
            yield f"event: job\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"
            if job.status in {"completed", "partial", "failed", "cancelled"}:
                break
            await asyncio.sleep(2)

    return StreamingResponse(events(), media_type="text/event-stream")


@router.post("/single-image-jobs/{job_id}/retry", response_model=MessageResponse, status_code=202)
def retry_single_image_job(
    job_id: UUID, payload: SingleImageRetryRequest, db: Db, user_id: User,
) -> MessageResponse:
    # 事务行锁使重试状态检查、入队状态写入在并发请求间原子化。
    job = _owned_single_job(db, job_id, user_id, for_update=True)
    if job.status not in {"partial", "failed", "waiting_rate_limit", "completed"}:
        raise HTTPException(status_code=409, detail="当前任务状态不能重试")
    if (
        job.error_code == "EXTERNAL_REFERENCE_UNAVAILABLE"
        and int((job.stage_snapshot or {}).get("external_reference_retry_count") or 0) >= 1
    ):
        raise HTTPException(status_code=409, detail="外部商品图获取已完成一次延迟重试，任务已终止")
    # 人工重试是一轮新的生成请求，每轮仍由底层执行首次请求和最多一次自动重试。
    job.status = "queued"
    job.retry_slot = payload.slot
    job.next_retry_at = None
    job.error_code = None
    job.error_message = None
    db.commit()
    run_single_image_job.send(str(job.id))
    return MessageResponse(message="任务已重新入队")


@router.post("/single-image-jobs/{job_id}/cancel", response_model=MessageResponse)
def cancel_single_image_job(job_id: UUID, db: Db, user_id: User) -> MessageResponse:
    job = _owned_single_job(db, job_id, user_id, for_update=True)
    if job.status == "cancelled":
        return MessageResponse(message="任务已取消")
    if job.status in {"completed", "partial", "failed", "cancelled"}:
        raise HTTPException(status_code=409, detail="任务已结束")
    job.status = "cancelled"
    db.commit()
    return MessageResponse(message="取消请求已记录")


@router.get("/files/{file_id}")
def get_managed_file(
    file_id: UUID, db: Db, user_id: User, download: bool = Query(False),
) -> FileResponse:
    record = db.scalar(select(ManagedFileRecord).where(
        ManagedFileRecord.id == file_id, ManagedFileRecord.owner_id == user_id,
    ))
    if not record:
        raise HTTPException(status_code=404, detail="文件不存在")
    path = Path(record.storage_path).resolve()
    try:
        path.relative_to(get_settings().storage_root.resolve())
    except ValueError as error:
        raise HTTPException(status_code=403, detail="文件路径非法") from error
    if not path.is_file():
        raise HTTPException(status_code=404, detail="文件不存在")
    return FileResponse(path, media_type=record.mime_type, filename=record.filename if download else None)
