"""Business-domain API routes."""

from __future__ import annotations

from fastapi import APIRouter
from app.api.route_support import *  # noqa: F401,F403
from app.api.route_support import (
    _ACTIVE_PRODUCT_STATUSES,
    _owned_batch,
    _reference_retry_scope,
    _snapshot_generation_inputs,
    _utc_now,
)
from app.api.batch_workflow_routes import retry_product
from app.export.xiaohongshu import XiaohongshuSettings

router = APIRouter(prefix="/api/v1")


def _xiaohongshu_inputs(db, batch):
    from app.export.xiaohongshu import export_fingerprint, local_generated_assets, settings_for_batch

    records = db.scalars(select(ProductRecord).where(ProductRecord.batch_id == batch.id)
                         .order_by(ProductRecord.created_at, ProductRecord.id)).all()
    drafts = [ProductDraft.model_validate(record.draft) for record in records]
    assets = {str(record.id): local_generated_assets(db.scalars(
        select(AssetRecord).where(AssetRecord.product_id == record.id).order_by(AssetRecord.position),
    ).all()) for record in records}
    settings = settings_for_batch(batch)
    return settings, export_fingerprint(drafts, assets, settings)


def _xiaohongshu_report(batch):
    from app.export.xiaohongshu import REPORT_NAME

    path = get_settings().storage_root / "batches" / str(batch.id) / "artifacts" / "xiaohongshu" / REPORT_NAME
    try:
        return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
    except (OSError, ValueError):
        return {}


@router.get("/batches/{batch_id}/xiaohongshu-export")
def get_xiaohongshu_export(batch_id: UUID, db: Db, user_id: User) -> dict:
    batch = _owned_batch(db, batch_id, user_id)
    if batch.template_key != "douyin-miaoshou-v1":
        raise HTTPException(status_code=404, detail="当前批次不提供小红书导出")
    settings, fingerprint = _xiaohongshu_inputs(db, batch)
    report = _xiaohongshu_report(batch)
    stale = bool(report and report.get("status") != "failed" and report.get("fingerprint") != fingerprint)
    return {"settings": settings.model_dump(), "status": "stale" if stale else report.get("status", "pending"),
            "ready_count": 0 if stale else report.get("ready_count", 0), "issues": [] if stale else report.get("issues", []),
            "packages": [{key: value for key, value in item.items() if key != "path"}
                         for item in report.get("packages", [])] if not stale else []}


@router.put("/batches/{batch_id}/xiaohongshu-export", response_model=XiaohongshuSettings)
def save_xiaohongshu_export(batch_id: UUID, payload: XiaohongshuSettings, db: Db, user_id: User):
    batch = _owned_batch(db, batch_id, user_id, for_update=True)
    if batch.template_key != "douyin-miaoshou-v1":
        raise HTTPException(status_code=404, detail="当前批次不提供小红书导出")
    raw = getattr(batch, "export_settings", None)
    batch.export_settings = {**(raw if isinstance(raw, dict) else {}), "xiaohongshu": payload.model_dump()}
    db.commit()
    return payload


@router.get("/batches/{batch_id}/result.xlsx")
def download_batch_result(batch_id: UUID, db: Db, user_id: User) -> FileResponse:
    batch = _owned_batch(db, batch_id, user_id)
    if batch.template_key not in {"amazon-us-v1", "douyin-miaoshou-v1", "miaoshou-crossborder-v1"}:
        raise HTTPException(status_code=404, detail="当前模板不生成 Excel")
    return _batch_artifact_response(db, batch_id, "batch_full_draft", user_id)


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
    if batch.template_key not in {"amazon-us-v1", "douyin-miaoshou-v1", "miaoshou-crossborder-v1"}:
        raise HTTPException(status_code=404, detail="当前模板不生成 Excel")
    finalize_batch_if_terminal(db, batch_id)
    db.commit()
    return MessageResponse(message="已按当前图片与商品数据刷新导出产物")


@router.get("/artifacts/{artifact_id}/download")
def download_artifact(artifact_id: UUID, db: Db, user_id: User) -> FileResponse:
    record = db.get(ArtifactRecord, artifact_id)
    if not record:
        raise HTTPException(status_code=404, detail="产物不存在")
    if record.batch_id:
        batch = _owned_batch(db, record.batch_id, user_id)
        if not _artifact_matches_template(record, batch.template_key):
            raise HTTPException(status_code=404, detail="当前模板不提供该产物")
        if record.kind.startswith("xiaohongshu_package_"):
            _, fingerprint = _xiaohongshu_inputs(db, batch)
            report = _xiaohongshu_report(batch)
            current_paths = {item["path"] for item in report.get("packages", [])}
            if report.get("fingerprint") != fingerprint or record.storage_path not in current_paths:
                raise HTTPException(status_code=409, detail="小红书数据已更新，请重新导出后下载")
    path = Path(record.storage_path).resolve()
    storage = get_settings().storage_root.resolve()
    try:
        path.relative_to(storage)
    except ValueError as error:
        raise HTTPException(status_code=403, detail="产物路径非法") from error
    if not path.is_file():
        raise HTTPException(status_code=404, detail="产物文件不存在")
    return FileResponse(path, media_type=record.mime_type, filename=record.filename)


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


def _batch_artifact_response(db: Session, batch_id: UUID, kind: str, user_id: str) -> FileResponse:
    batch = _owned_batch(db, batch_id, user_id)
    record = db.scalar(select(ArtifactRecord).where(
        ArtifactRecord.batch_id == batch_id, ArtifactRecord.kind == kind,
    ))
    if not record or not _artifact_matches_template(record, batch.template_key) or not Path(record.storage_path).is_file():
        raise HTTPException(status_code=404, detail="批次结果尚未生成")
    return FileResponse(Path(record.storage_path), media_type=record.mime_type, filename=record.filename)


@router.get("/batches/{batch_id}/artifacts")
def list_artifacts(batch_id: UUID, db: Db, user_id: User) -> list[dict[str, object]]:
    batch = _owned_batch(db, batch_id, user_id)
    kinds = (
        {"batch_full_draft", "batch_import_ready", "xiaohongshu_report"}
        if batch.template_key in {"douyin-miaoshou-v1", "miaoshou-crossborder-v1"}
        else {"batch_full_draft", "optimized_copy"}
    )
    records = db.scalars(select(ArtifactRecord).where(
        ArtifactRecord.batch_id == batch_id,
        (ArtifactRecord.kind.in_(kinds) | ArtifactRecord.kind.like("xiaohongshu_package_%"))
        if batch.template_key == "douyin-miaoshou-v1" else ArtifactRecord.kind.in_(kinds),
    )).all()
    return [
        {"id": item.id, "kind": item.kind, "filename": item.filename, "product_id": item.product_id}
        for item in records if _artifact_matches_template(item, batch.template_key)
    ]


def _artifact_matches_template(record: ArtifactRecord, template_key: str) -> bool:
    if template_key == "miaoshou-crossborder-v1":
        return (
            record.kind in {"batch_full_draft", "batch_import_ready"}
            and Path(record.filename).suffix.lower() == ".xlsx"
            and Path(record.storage_path).suffix.lower() == ".xlsx"
        )
    if template_key == "douyin-miaoshou-v1":
        if record.kind.startswith("xiaohongshu_package_"):
            return Path(record.filename).suffix.lower() == Path(record.storage_path).suffix.lower() == ".zip"
        if record.kind == "xiaohongshu_report":
            return Path(record.filename).suffix.lower() == Path(record.storage_path).suffix.lower() == ".json"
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


@router.get("/batches/{batch_id}/validated-result.xlsx")
def download_validated_batch_result(batch_id: UUID, db: Db, user_id: User) -> FileResponse:
    batch = _owned_batch(db, batch_id, user_id)
    if batch.template_key not in {"amazon-us-v1", "douyin-miaoshou-v1", "miaoshou-crossborder-v1"}:
        raise HTTPException(status_code=404, detail="当前模板不生成 Excel")
    return _batch_artifact_response(db, batch_id, "batch_import_ready", user_id)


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


@router.get("/batches/{batch_id}/blockers")
def list_batch_blockers(batch_id: UUID, db: Db, user_id: User) -> list[dict[str, object]]:
    batch = _owned_batch(db, batch_id, user_id)
    records = db.scalars(select(ValidationIssueRecord).where(
        ValidationIssueRecord.batch_id == batch_id,
        ValidationIssueRecord.level == "error",
    ).order_by(ValidationIssueRecord.excel_row, ValidationIssueRecord.created_at)).all()
    grouped = {}
    for item in records:
        key = str(item.product_id or "batch")
        row = grouped.setdefault(key, {"id": key, "product_id": item.product_id, "issues": [], "messages": []})
        message = f"抖音：{item.message}" if batch.template_key == "douyin-miaoshou-v1" else item.message
        if message not in row["messages"]:
            row["messages"].append(message)
        detail = {"code": item.code, "message": item.message, "sku": item.sku,
                  "field": item.field, "excel_row": item.excel_row}
        if detail not in row["issues"]:
            row["issues"].append(detail)
    if batch.template_key == "douyin-miaoshou-v1":
        report = _xiaohongshu_report(batch)
        _, fingerprint = _xiaohongshu_inputs(db, batch)
        for item in report.get("issues", []) if report.get("fingerprint") == fingerprint or report.get("status") == "failed" else []:
            key = str(item.get("product_id") or "batch")
            row = grouped.setdefault(key, {"id": key, "product_id": item.get("product_id"), "issues": [], "messages": []})
            for message in item["messages"]:
                text = f"小红书：{message}"
                if text not in row["messages"]:
                    row["messages"].append(text)
                    row["issues"].append({"code": "XIAOHONGSHU_EXPORT", "message": text, "sku": None, "field": None, "excel_row": None})
    return [{**row, "code": "PRODUCT_BLOCKERS", "message": "；".join(row["messages"]),
             "issue_count": len(row["messages"]), "sku": None, "field": None, "excel_row": None}
            for row in grouped.values()]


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


