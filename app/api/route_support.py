"""Shared dependencies and helpers for business-domain API routes."""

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

from fastapi import Depends, File, Form, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse, StreamingResponse
from PIL import Image, UnidentifiedImageError
from sqlalchemy import delete, func, select, text
from sqlalchemy.orm import Session, selectinload

from app.api.dependencies import current_user_id
from app.api.schemas import (
    BatchDetail, BatchRunRequest, BatchSummary, BulkUpdateRequest,
    GeneratedImagesResponse, MessageResponse, ProductPatch, ValidationResponse,
)
from app.api.service import batch_detail, product_from_record, refresh_batch_status, sync_product_children
from app.api.validation import validate_products
from app.db.models import (
    ArtifactRecord, AssetRecord, BatchRecord, ImageGenerationTaskRecord, ImportRecord,
    JobAttemptRecord, PipelineStepRecord, ProductRecord, ValidationIssueRecord,
)
from app.db.session import get_db
from app.worker.dispatch import dispatch_queued_product, prepare_product_dispatch, publish_product_dispatch
from app.worker.locks import import_lock_key
from app.domain.contracts import AssetRole, BatchStatus, FieldSource, ImageTextLanguage, InputAsset, ProductDraft, ProductStatus, SourceField
from app.domain.state_machine import ensure_product_transition
from app.export.templates import get_platform_template
from app.importers.service import import_content_sha256
from app.pipeline.context import context_from_product
from app.product_sources.contracts import ProductSourceKind
from app.settings import get_settings
from app.worker.actors import (
    approve_product_generated_subjects, finalize_batch_if_terminal, parse_import, recover_stale_jobs,
    run_image_generation_slot, run_product,
)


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
        **({"allow_pending_preparation": True} if "_preparation" in draft.form_data else {}),
    )


def _reference_retry_scope(product: ProductRecord, step: PipelineStepRecord | None) -> str | None:
    from app.pipeline.reference_retry import reference_retry_scope

    if step is None or getattr(step, "status", None) != "failed":
        return None
    output = get_settings().storage_root / "batches" / str(product.batch_id) / "pipeline" / "products" / str(product.id)
    return reference_retry_scope(
        output, step.error_code, (getattr(product, "stage_snapshot", None) or {}).get("last_reference_retry_scope"),
    )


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
    digest = (getattr(record, "summary", None) or {}).get("content_sha256") or import_content_sha256(source)
    lock_key = import_lock_key(record.batch_id, record.kind, digest)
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
































































































