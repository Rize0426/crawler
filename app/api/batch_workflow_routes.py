"""Business-domain API routes."""

from __future__ import annotations

from fastapi import APIRouter
from app.api.route_support import *  # noqa: F401,F403
from app.api.route_support import (
    _ACTIVE_PRODUCT_STATUSES,
    _managed_storage_target,
    _move_to_tombstone,
    _owned_batch,
    _reference_retry_scope,
    _remove_storage_path,
    _require_editable_products,
    _snapshot_generation_inputs,
    _try_lock_import_worker,
    _try_lock_product_workers,
    _utc_now,
)

router = APIRouter(prefix="/api/v1")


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
    run_issues = validate_products(
        [product_from_record(record) for record in records], batch.template_key, defer_preparation=True,
    )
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


@router.post("/maintenance/recover", response_model=MessageResponse, status_code=202)
def recover_jobs(user_id: User) -> MessageResponse:
    """手动触发数据库恢复扫描，适用于 Redis 清空或 worker 重启后。"""

    recover_stale_jobs.send()
    return MessageResponse(message="恢复扫描已进入维护队列")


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
    issues = validate_products(drafts, batch.template_key, defer_preparation=True)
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


@router.get("/batches/{batch_id}", response_model=BatchDetail)
def get_batch(batch_id: UUID, db: Db, user_id: User) -> BatchDetail:
    _owned_batch(db, batch_id, user_id)
    return batch_detail(db, batch_id)


@router.get("/batches/{batch_id}/events")
async def batch_events(batch_id: UUID, db: Db, user_id: User) -> StreamingResponse:
    from starlette.concurrency import run_in_threadpool

    def authorize():
        try:
            _owned_batch(db, batch_id, user_id)
        finally:
            db.rollback()

    def snapshot():
        try:
            db.expire_all()
            detail = batch_detail(db, batch_id)
            return detail.status, detail.model_dump_json()
        finally:
            # Release the read transaction before waiting on the client or timer.
            db.rollback()

    await run_in_threadpool(authorize)

    async def events():
        last_payload = ""
        while True:
            status, payload = await run_in_threadpool(snapshot)
            if payload != last_payload:
                yield f"event: batch\ndata: {payload}\n\n"
                last_payload = payload
            if status in {BatchStatus.COMPLETED, BatchStatus.COMPLETED_WITH_BLOCKERS, BatchStatus.CANCELLED, BatchStatus.FAILED}:
                break
            await asyncio.sleep(1)

    return StreamingResponse(events(), media_type="text/event-stream")


