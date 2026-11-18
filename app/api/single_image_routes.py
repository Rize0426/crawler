"""Single-image job and managed-file endpoints."""

from __future__ import annotations

import asyncio
import hashlib
import shutil
from pathlib import Path
from typing import Annotated, Any
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse, StreamingResponse
from PIL import Image, UnidentifiedImageError
from sqlalchemy import delete, select, text
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from app.api.dependencies import current_user_id
from app.api.schemas import (
    ManagedFileResponse,
    MessageResponse,
    SingleImageJobResponse,
    SingleImageRetryRequest,
)
from app.db.models import ManagedFileRecord, SingleImageJobRecord
from app.db.session import get_db
from app.domain.contracts import ImageTextLanguage
from app.product_sources.contracts import ProductSourceKind
from app.product_sources.routing import source_route_for_language, source_route_for_source
from app.settings import get_settings
from app.worker.actors import run_single_image_job


router = APIRouter(prefix="/api/v1")
Db = Annotated[Session, Depends(get_db)]
User = Annotated[str, Depends(current_user_id)]

_PRIVATE_JOB_PAYLOAD_KEYS = {
    "file", "path", "output", "output_dir", "storage_path",
    "input_path", "selected_files", "selected_reference_paths",
}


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


def _redact_job_storage_paths(value: Any) -> Any:
    """Remove server-local paths from worker snapshots while retaining public URLs."""

    if isinstance(value, dict):
        return {
            key: _redact_job_storage_paths(item)
            for key, item in value.items()
            if key not in _PRIVATE_JOB_PAYLOAD_KEYS
        }
    if isinstance(value, list):
        return [_redact_job_storage_paths(item) for item in value]
    return value


def _single_job_response(
    db: Session, job: SingleImageJobRecord, *, records: list[ManagedFileRecord] | None = None,
) -> SingleImageJobResponse:
    if records is None:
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
def list_single_image_jobs(
    db: Db, user_id: User,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> list[SingleImageJobResponse]:
    jobs = db.scalars(
        select(SingleImageJobRecord)
        .where(SingleImageJobRecord.owner_id == user_id)
        .order_by(SingleImageJobRecord.created_at.desc(), SingleImageJobRecord.id.desc())
        .limit(limit).offset(offset)
    ).all()
    if not jobs:
        return []
    files = db.scalars(select(ManagedFileRecord).where(
        ManagedFileRecord.owner_id == user_id,
        ManagedFileRecord.single_image_job_id.in_([job.id for job in jobs]),
    ).order_by(ManagedFileRecord.created_at)).all()
    by_job: dict[UUID, list[ManagedFileRecord]] = {}
    for file in files:
        by_job.setdefault(file.single_image_job_id, []).append(file)
    return [_single_job_response(db, job, records=by_job.get(job.id, [])) for job in jobs]


@router.post("/single-image-jobs", response_model=SingleImageJobResponse, status_code=202)
def create_single_image_job(
    db: Db, user_id: User, image: UploadFile = File(...),
    product_source: ProductSourceKind = Form(ProductSourceKind.AMAZON),
    image_text_language: ImageTextLanguage = Form(ImageTextLanguage.EN),
    product_title: str = Form(""), product_name: str = Form(""), product_info: str = Form(""),
    upload_to_oss: bool = Form(False),
) -> SingleImageJobResponse:
    """Validate an uploaded product image and dispatch its worker job."""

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
    job = _owned_single_job(db, job_id, user_id, for_update=True)
    if job.status not in {"completed", "partial", "failed", "cancelled"}:
        raise HTTPException(status_code=409, detail="进行中的任务请先取消后再删除")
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
    def authorize():
        try:
            _owned_single_job(db, job_id, user_id)
        finally:
            db.rollback()

    def snapshot():
        try:
            db.expire_all()
            job = _owned_single_job(db, job_id, user_id)
            return job.status, _single_job_response(db, job).model_dump_json()
        finally:
            db.rollback()

    await run_in_threadpool(authorize)

    async def events():
        last_payload = ""
        while True:
            status, payload = await run_in_threadpool(snapshot)
            if payload != last_payload:
                yield f"event: job\ndata: {payload}\n\n"
                last_payload = payload
            if status in {"completed", "partial", "failed", "cancelled"}:
                break
            await asyncio.sleep(2)

    return StreamingResponse(events(), media_type="text/event-stream")


@router.post("/single-image-jobs/{job_id}/retry", response_model=MessageResponse, status_code=202)
def retry_single_image_job(
    job_id: UUID, payload: SingleImageRetryRequest, db: Db, user_id: User,
) -> MessageResponse:
    job = _owned_single_job(db, job_id, user_id, for_update=True)
    if job.status not in {"partial", "failed", "waiting_rate_limit", "completed"}:
        raise HTTPException(status_code=409, detail="当前任务状态不能重试")
    if (
        job.error_code == "EXTERNAL_REFERENCE_UNAVAILABLE"
        and int((job.stage_snapshot or {}).get("external_reference_retry_count") or 0) >= 1
    ):
        raise HTTPException(status_code=409, detail="外部商品图获取已完成一次延迟重试，任务已终止")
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
