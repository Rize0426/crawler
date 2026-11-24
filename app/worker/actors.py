"""商品导入与流水线 actor。

消息只传数据库 ID。actor 每次从 PostgreSQL 读取最新快照，并通过数据库唯一约束
保证重复投递不会重复提交已成功阶段。
"""

from __future__ import annotations

import hashlib
import json
import logging
import mimetypes
import re
import socket
import shutil
import time
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import UUID, uuid4

import dramatiq
from dramatiq.middleware.time_limit import TimeLimitExceeded
from sqlalchemy import delete, select, text

from app.db.models import (
    ArtifactRecord, AssetRecord, BatchRecord, ImageGenerationTaskRecord, ImportRecord, JobAttemptRecord,
    PipelineStepRecord, ProductRecord, SingleImageJobRecord, ValidationIssueRecord,
)
from app.db.session import SessionLocal
from PIL import Image

from app.domain.contracts import (
    AssetRole, BatchStatus, FieldSource, ImageTextLanguage, InputAsset, IssueLevel, ProductDraft,
    ProductStatus, SourceField, StepStatus, ValidationIssue,
)
from app.product_sources.contracts import ProductSourceKind
from app.domain.state_machine import aggregate_batch_status
from app.export.batch_excel import VerifiedAssetUrls, export_batch
from app.config import load_dotenv
from app.diagnostics import diagnostic_context, diagnostic_event, diagnostic_phase
from app.importers import (
    apply_vision_form_data, complete_missing_fields, import_archive, import_json, import_loose_files,
    import_txt, merge_txt_context,
)
from app.importers.service import import_content_sha256
from app.importers.deduplication import find_duplicate_import
from app.importers.listing import parse_listing_text
from app.importers.vision import analyze_product_images
from app.io_utils import atomic_write_text, save_json
from app.paths import ROOT
from app.export.copy_adapter import adapt_listing_for_template
from app.export.templates import get_platform_template
from app.pipeline.context import context_from_product
from app.pipeline.stages import collect_candidates, export_product, generate_copy, generate_images, rank_candidates, upload_assets
from app.settings import get_settings
from app.worker.broker import broker  # noqa: F401  导入即完成 broker 注册
from app.worker.dispatch import dispatch_queued_product
from app.worker.locks import import_lock_key as _import_lock_key
from app.vision.contracts import ExternalReferenceUnavailable, VisionRateLimited, VisionTransientFailure
from app.generation.rate_limit import ImageGenerationCancelled


logger = logging.getLogger(__name__)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _batch_cancelled(batch: BatchRecord | None) -> bool:
    return batch is not None and getattr(batch, "cancel_requested_at", None) is not None


def _cancel_product_record(product: ProductRecord | None, message: str = "批次已取消") -> None:
    if product is None:
        return
    product.status = ProductStatus.CANCELLED.value
    product.dispatch_token = None
    product.dispatch_expires_at = None
    draft = ProductDraft.model_validate(product.draft)
    draft.status = ProductStatus.CANCELLED
    draft.last_error = message
    product.draft = draft.model_dump(mode="json")
    product.stage_snapshot = {
        **(getattr(product, "stage_snapshot", None) or {}),
        "stage": "cancelled", "state": "cancelled",
        "last_error": message, "subject_review_token": None,
        "subject_review_started_at": None, "subject_review_retry_at": None,
        "updated_at": _utc_now().isoformat(),
    }


def _contains_cjk(value: object) -> bool:
    """判断视觉回填值是否仍为中文，避免未翻译内容进入英文 Listing 栏位。"""
    return bool(re.search(r"[\u3400-\u9fff]", str(value or "")))


def _preserve_vision_listing_sources(form_data: object, draft: ProductDraft) -> dict:
    """视觉 Listing 文本只保存为原文，禁止直接写入发布模板字段。"""

    if not isinstance(form_data, dict):
        return {}
    filtered = dict(form_data)
    for key in ("product_name", "title", "description", "core_keyword"):
        value = filtered.pop(key, None)
        if value in (None, ""):
            continue
        target_key = {
            "product_name": "vision_source_title", "title": "vision_source_title",
            "description": "vision_source_description", "core_keyword": "vision_source_search_terms",
        }[key]
        filtered.setdefault(target_key, value)
        if _contains_cjk(value):
            zh_key = {
                "product_name": "title_zh", "title": "title_zh",
                "description": "description_zh", "core_keyword": "search_terms_zh",
            }[key]
            filtered.setdefault(zh_key, value)
    selling_points = filtered.get("selling_points")
    if isinstance(selling_points, (list, str)) and selling_points not in ("", []):
        filtered.setdefault("vision_source_bullets", selling_points)
        if (
            isinstance(selling_points, list) and any(_contains_cjk(item) for item in selling_points)
            or isinstance(selling_points, str) and _contains_cjk(selling_points)
        ):
            filtered.setdefault("bullets_zh", selling_points)
        filtered.pop("selling_points", None)
    return filtered


def _import_summary_required_fields(draft: ProductDraft, template_key: str) -> dict[str, object]:
    """按发布模板生成导入摘要，避免妙手批次继续提示 Amazon 专属字段。"""

    template = get_platform_template(template_key)
    first_sku = draft.skus[0] if draft.skus else None
    product_fields: dict[str, tuple[str, object]] = {
        "spu": ("商品ID" if template.form_profile == "miaoshou-v1" else "SPU", draft.spu.value),
        "title": (template.title_label, draft.title.value or draft.listing.english_title.value),
        "listing.english_title": (template.title_label, draft.listing.english_title.value or draft.title.value),
        "category_id": ("类目 ID", draft.category_id.value),
        "brand_id": ("品牌 ID", draft.brand_id.value),
        "weight": ("重量", draft.weight.value),
        "product_length": ("商品长度", draft.product_length.value),
        "product_width": ("商品宽度", draft.product_width.value),
        "product_height": ("商品高度", draft.product_height.value),
    }
    required = {
        product_fields[field_name][0]: product_fields[field_name][1]
        for field_name in template.required_product_fields
        if field_name in product_fields
    }
    sku_labels = (
        ("SKU编码", "SKU价格", "SKU库存")
        if template.form_profile == "miaoshou-v1"
        else ("SKU", "价格", "库存")
    )
    required.update({
        sku_labels[0]: first_sku.sku.value if first_sku else None,
        sku_labels[1]: first_sku.price.value if first_sku else None,
        sku_labels[2]: first_sku.stock.value if first_sku else None,
    })
    return required


def _preferred_listing_text_path(paths: list[Path]) -> Path | None:
    """优先把明确 Listing 文案传给视觉服务，资产说明只作为合并参考。"""

    for path in paths:
        try:
            text = merge_txt_context([path])
        except OSError:
            continue
        parsed = parse_listing_text(text, filename=path.name)
        if parsed.get("is_listing") and not parsed.get("is_asset_guide"):
            return path
    return paths[0] if paths else None


def _save_product(
    db, batch_id: UUID, draft: ProductDraft, *, input_hash: str | None = None,
    processing_source: bool = False,
) -> ProductRecord:
    """Persist one product per batch/import content, including on message replay."""

    from app.api.service import sync_product_children

    if input_hash:
        existing = db.scalar(select(ProductRecord).where(
            ProductRecord.batch_id == batch_id,
            ProductRecord.input_hash == input_hash,
        ))
        if existing is not None:
            return existing
    draft.batch_id = batch_id
    if not processing_source:
        draft.form_data.pop("_processing_action_reference", None)
    record = ProductRecord(
        id=draft.id, batch_id=batch_id, version=draft.version, status=draft.status.value,
        spu=draft.spu.value, draft=draft.model_dump(mode="json"), input_hash=input_hash,
    )
    db.add(record)
    db.flush()
    sync_product_children(db, record, draft)
    return record


def _draft_sku_candidates(draft: ProductDraft) -> list[str]:
    """返回可交给视觉模型的非空 SKU 编码，保持草稿顺序并去重。"""

    return list(dict.fromkeys(
        str(sku.sku.value).strip()
        for sku in draft.skus
        if sku.sku.value not in (None, "") and str(sku.sku.value).strip()
    ))


def _matched_sku_id(draft: ProductDraft, sku_labels: list[str]) -> UUID | None:
    """单标签唯一命中时绑定 SKU；无标签且仅一个候选时采用该唯一候选。"""

    skus_by_code: dict[str, list] = {}
    for sku in draft.skus:
        code = str(sku.sku.value or "").strip()
        if code:
            skus_by_code.setdefault(code, []).append(sku)
    if len(sku_labels) == 1 and len(skus_by_code.get(sku_labels[0], [])) == 1:
        return skus_by_code[sku_labels[0]][0].id
    candidates = [items[0] for items in skus_by_code.values() if len(items) == 1]
    if not sku_labels and len(skus_by_code) == 1 and len(candidates) == 1:
        return candidates[0].id
    return None


def _apply_visual_asset_classification(
    draft: ProductDraft,
    image_results: list[dict],
    sku_candidates: list[str],
) -> None:
    """写回视觉分类；重复规格槽保留角色并解除绑定，等待人工复核。"""

    occupied_spec_slots: set[tuple[UUID, str]] = set()
    for index, asset in enumerate(draft.assets):
        if index >= len(image_results):
            continue
        result = image_results[index]
        # 兼容云端白底标记与本地分类器的提示字段，统一传播到资产记录。
        asset.white_background = bool(
            result.get("white_background") or result.get("white_background_hint")
        )
        sku_labels = list(dict.fromkeys(
            str(label).strip()
            for label in (result.get("sku_labels") or [])
            if str(label).strip() in sku_candidates
        ))
        asset.sku_labels = sku_labels
        matched_sku_id = _matched_sku_id(draft, sku_labels)
        if matched_sku_id is not None:
            asset.sku_id = matched_sku_id
        try:
            role = str(result.get("role"))
            if role in {
                AssetRole.SPEC_1_IMAGE.value,
                AssetRole.SPEC_2_IMAGE.value,
                AssetRole.SPEC_3_IMAGE.value,
            } and asset.sku_id is not None:
                slot = (asset.sku_id, role)
                if slot in occupied_spec_slots:
                    # 不把专用规格图片降级为详情图，避免混入轮播；解除绑定后交由人工选择。
                    asset.sku_id = None
                else:
                    occupied_spec_slots.add(slot)
            asset.role = AssetRole(role)
        except ValueError:
            pass


def _prepare_uploaded_product(db, record: ImportRecord, source: Path, content_sha256: str) -> None:
    with diagnostic_context(
        trace_path=source / "prepared" / "processing-diagnostics.jsonl",
        batch_id=str(record.batch_id), import_id=str(record.id), processing_run_id=uuid4().hex,
    ), diagnostic_phase(logger, "product_processing_import"):
        created_at = getattr(record, "created_at", None)
        dispatch_delay = (
            round((_utc_now() - created_at).total_seconds(), 3)
            if isinstance(created_at, datetime) and created_at.tzinfo is not None else None
        )
        diagnostic_event(
            logger, "processing_dispatched", submission_age_seconds=dispatch_delay,
            queue_wait_seconds=(getattr(record, "summary", None) or {}).get("queue_wait_seconds"),
            retry_count=getattr(record, "retry_count", 0),
        )
        _prepare_uploaded_product_impl(db, record, source, content_sha256)


def _prepare_uploaded_product_impl(db, record: ImportRecord, source: Path, content_sha256: str) -> None:
    from app.product_processing import PROCESSING_PROFILES, prepare_product

    batch = db.get(BatchRecord, record.batch_id)
    if batch is None or batch.template_key not in PROCESSING_PROFILES:
        raise ValueError("PROCESSING_TEMPLATE_UNSUPPORTED: 当前模板尚未配置商品处理规则")
    record_id = record.id

    def cancelled() -> bool:
        with SessionLocal() as check_db:
            status = check_db.scalar(select(ImportRecord.status).where(ImportRecord.id == record_id))
            return status is None or status == "cancelled"

    def progress(stage: str, snapshot: dict | None = None) -> None:
        # Image heartbeats run on another thread, so each update owns its session.
        with SessionLocal() as progress_db:
            active = progress_db.scalar(select(ImportRecord).where(
                ImportRecord.id == record_id,
            ).with_for_update())
            if active is None or active.status != "parsing":
                raise ImageGenerationCancelled("商品处理已取消")
            active.summary = {
                **(active.summary or {}), "processing_stage": stage,
                "processing_progress": {
                    **((active.summary or {}).get("processing_progress") or {}), **snapshot,
                } if snapshot else {},
            }
            active.updated_at = _utc_now()
            progress_db.commit()

    paths = sorted(path for path in source.iterdir() if path.is_file())
    config = load_dotenv(ROOT / ".env")
    draft = prepare_product(paths, source / "prepared", config, progress, cancelled, template_key=batch.template_key)
    if batch.template_key in {"miaoshou-crossborder-v1", "amazon-us-v1"}:
        draft.batch_id = record.batch_id
        progress("翻译并校验 Amazon 英文文案" if batch.template_key == "amazon-us-v1" else "翻译并校验跨境英文文案")
        draft, copy_audit = adapt_listing_for_template(draft, batch.template_key, config)
        draft.form_data["_publication_copy_audit"] = copy_audit
        if batch.template_key == "amazon-us-v1" and draft.listing.english_title.value:
            draft.title = draft.listing.english_title.model_copy(deep=True)
    batch = db.scalar(select(BatchRecord).where(BatchRecord.id == record.batch_id)
                      .with_for_update().execution_options(populate_existing=True))
    if batch is None or _batch_cancelled(batch) or batch.status in {"queued", "running"}:
        raise ValueError("BATCH_ALREADY_RUNNING: 批次正在执行或已取消，处理结果未追加")
    record = db.scalar(select(ImportRecord).where(ImportRecord.id == record.id)
                       .with_for_update().execution_options(populate_existing=True))
    if record is None or record.status != "parsing":
        raise ImageGenerationCancelled("商品处理已取消")
    input_hash = hashlib.sha256(f"product_processing:{content_sha256}".encode()).hexdigest()
    product = _save_product(db, record.batch_id, draft, input_hash=input_hash, processing_source=True)
    required = _import_summary_required_fields(draft, batch.template_key)
    record.summary = {
        **(record.summary or {}), "product_ids": [str(product.id)],
        "publication_copy_adapter": draft.form_data.get("_publication_copy_audit", {}),
        "image_count": len(draft.assets), "processing_stage": "已回填商品草稿",
        "detected_fields": [name for name, value in required.items() if value not in (None, "")],
        "missing_fields": [name for name, value in required.items() if value in (None, "")],
        "requires_review": True,
    }
    extraction_issues = draft.form_data.get("_processing_extraction", {}).get("review_issues", [])
    warnings = [str(issue["reason"]) for issue in extraction_issues if isinstance(issue, dict) and issue.get("reason")]
    if draft.form_data.get("_amazon_copy_error"):
        warnings.append(draft.form_data["_amazon_copy_error"])
    if warnings:
        record.summary = {**record.summary, "vision": {"warnings": warnings}}
    record.status = "completed"
    record.error_code = record.error_message = None
    db.commit()


@dramatiq.actor(queue_name="imports", max_retries=2, min_backoff=5000)
def parse_import(import_id: str) -> None:
    """解析上传文件。校验失败只标记当前导入，不影响同批其他文件。"""

    with SessionLocal() as db:
        record = db.get(ImportRecord, UUID(import_id))
        if not record or record.status != "pending":
            return
        received_at = _utc_now()
        queued_at = getattr(record, "updated_at", None) or getattr(record, "created_at", None)
        source = Path(record.storage_path)
        content_sha256 = (getattr(record, "summary", None) or {}).get("content_sha256") or import_content_sha256(source)
        lock_key: int | None = None
        lock_acquired = False
        lock_connection = None
        if db.bind and db.bind.dialect.name == "postgresql":
            lock_key = _import_lock_key(record.batch_id, record.kind, content_sha256)
            # ORM commit 会归还连接池；锁必须固定在独立 Connection 上才能跨完整导入流程。
            lock_connection = db.bind.connect()
            lock_acquired = bool(lock_connection.scalar(
                text("SELECT pg_try_advisory_lock(:key)"), {"key": lock_key},
            ))
            lock_connection.commit()
            if not lock_acquired:
                lock_connection.close()
                return
        started_at = time.monotonic()
        timings: dict[str, float] = {}
        try:
            # 会话锁跨事务提交继续生效；取锁后必须重读状态，避免重复消息使用旧快照。
            record = db.scalar(
                select(ImportRecord)
                .where(ImportRecord.id == record.id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            if record is None or record.status != "pending":
                return
            duplicate = find_duplicate_import(
                db, record.batch_id, content_sha256,
                processing=getattr(record, "kind", "") == "product_processing", before=record,
            )
            summary = dict(record.summary or {})
            summary["content_sha256"] = content_sha256
            if isinstance(queued_at, datetime) and queued_at.tzinfo is not None:
                summary["queue_wait_seconds"] = round(max(
                    0.0, (received_at - queued_at).total_seconds(),
                ), 3)
            record.summary = summary
            if duplicate:
                timings["total_seconds"] = round(time.monotonic() - started_at, 3)
                record.summary = {**summary, "timings": timings}
                record.status = "failed"
                record.error_code = "DUPLICATE_IMPORT"
                record.error_message = f"该文件与本批次中的 {duplicate.original_name} 内容相同，未重复生成商品"
                db.commit()
                return
            record.status = "parsing"
            db.commit()

            if getattr(record, "kind", "") == "product_processing":
                _prepare_uploaded_product(db, record, source, content_sha256)
                db.refresh(record)
                record.summary = {**(record.summary or {}), "timings": {
                    **timings, "total_seconds": round(time.monotonic() - started_at, 3),
                }}
                db.commit()
                return

            suffix = source.suffix.lower()
            vision_config = load_dotenv(ROOT / ".env")
            batch = db.get(BatchRecord, record.batch_id)
            template_key = batch.template_key if batch else "amazon-us-v1"
            txt_path_for_vision: Path | None = None
            txt_content_for_vision: str | None = None
            phase_started = time.monotonic()
            if source.is_dir():
                loose_files = sorted(path for path in source.iterdir() if path.is_file())
                txt_candidates = [path for path in loose_files if path.suffix.lower() in {".txt", ".docx"}]
                txt_path_for_vision = _preferred_listing_text_path(txt_candidates)
                txt_content_for_vision = merge_txt_context(txt_candidates) if txt_candidates else None
                draft = import_loose_files(loose_files)
            elif suffix in {".zip", ".rar"}:
                extracted = source.parent / "extracted"
                if extracted.exists():
                    shutil.rmtree(extracted)
                draft = import_archive(source, extracted)
                txt_candidates = sorted(path for path in extracted.rglob("*") if path.is_file() and path.suffix.lower() in {".txt", ".docx"})
                txt_path_for_vision = _preferred_listing_text_path(txt_candidates)
                txt_content_for_vision = merge_txt_context(txt_candidates) if txt_candidates else None
            elif suffix in {".txt", ".docx"}:
                draft = import_txt(source)
                txt_path_for_vision = source
                txt_content_for_vision = merge_txt_context([source])
            elif suffix == ".json":
                draft = import_json(source)
            else:
                raise ValueError("IMPORT_TYPE_UNSUPPORTED")
            timings["local_parse_seconds"] = round(time.monotonic() - phase_started, 3)
            # 带图导入稍后已有一次包含同份原文的视觉解析，不预先重复请求文本模型。
            phase_started = time.monotonic()
            from app.config import unified_preparation_enabled

            unified = unified_preparation_enabled(vision_config)
            if txt_content_for_vision and not unified:
                draft, light_model_audit = complete_missing_fields(
                    draft, txt_content_for_vision, vision_config,
                    source_file=txt_path_for_vision.name if txt_path_for_vision else "light_model",
                    form_profile=get_platform_template(template_key).form_profile,
                    allow_model=not bool(draft.assets),
                )
            else:
                light_model_audit = {"called": False, "requested_fields": []}
            timings["light_model_seconds"] = round(time.monotonic() - phase_started, 3)
            image_paths = [Path(asset.path) for asset in draft.assets]
            # 散装上传使用 source-xxx 内部文件名；分类提示必须读取用户原始文件名。
            original_names = (record.summary or {}).get("filenames") if source.is_dir() else None
            original_by_stored = {
                f"source-{index:03d}{Path(name).suffix.lower()}": Path(name).name
                for index, name in enumerate(original_names or [], 1) if isinstance(name, str)
            } if isinstance(original_names, list) else {}
            image_filenames = [
                original_by_stored.get(Path(asset.path).name, asset.filename) for asset in draft.assets
            ]
            if unified:
                from app.product_preparation import prepare_import_product

                for asset, filename in zip(draft.assets, image_filenames):
                    asset.filename = filename
                phase_started = time.monotonic()
                draft, prepared_vision, preparation_audit = prepare_import_product(
                    draft, txt_content_for_vision or draft.listing.raw_text or "", vision_config,
                    template_key=template_key, destination=(source if source.is_dir() else source.parent) / "prepared",
                )
                timings["preparation_seconds"] = round(time.monotonic() - phase_started, 3)
                light_model_audit = {"called": False, "reason": "shared_with_preparation",
                                     "preparation": preparation_audit}
            sku_candidates = _draft_sku_candidates(draft)
            phase_started = time.monotonic()
            vision = prepared_vision if unified else analyze_product_images(
                image_paths, vision_config, txt_path=txt_path_for_vision,
                txt_content=txt_content_for_vision, sku_candidates=sku_candidates,
                main_detail_only=get_platform_template(template_key).form_profile == "miaoshou-v1",
                image_filenames=image_filenames,
            ) if image_paths else {
                "available": False, "same_subject": None, "warnings": ["未上传图片，无法执行视觉分类"],
                "requires_review": True, "form_data": {}, "main_image": None,
                "size_chart_images": [], "detail_images": [], "excluded_style_references": [],
            }
            timings["vision_seconds"] = round(time.monotonic() - phase_started, 3)
            from app.importers.main_image import ensure_import_main_image

            phase_started = time.monotonic()
            import_record_id = record.id

            def import_cancelled() -> bool:
                with SessionLocal() as check_db:
                    status = check_db.scalar(select(ImportRecord.status).where(ImportRecord.id == import_record_id))
                    return status is None or status == "cancelled"

            vision = ensure_import_main_image(
                draft, vision, vision_config,
                (source if source.is_dir() else source.parent) / "prepared",
                cancel_check=import_cancelled,
            )
            timings["main_image_seconds"] = round(time.monotonic() - phase_started, 3)
            # 视觉服务只保留原文；发布模板适配器在下一步负责目标语言与平台字段。
            if not unified:
                apply_vision_form_data(
                    draft,
                    _preserve_vision_listing_sources(vision.get("form_data"), draft),
                    source_file=txt_path_for_vision.name if txt_path_for_vision else "vision_api",
                )
            if (light_model_audit.get("reason") == "deferred_to_image_analysis"
                    and (not vision.get("available") or vision.get("provider") == "local_rules")):
                phase_started = time.monotonic()
                draft, light_model_audit = complete_missing_fields(
                    draft, txt_content_for_vision, vision_config,
                    source_file=txt_path_for_vision.name if txt_path_for_vision else "light_model",
                    form_profile=get_platform_template(template_key).form_profile,
                )
                timings["light_model_fallback_seconds"] = round(time.monotonic() - phase_started, 3)
            phase_started = time.monotonic()
            draft.batch_id = record.batch_id
            draft, publication_copy_adapter = adapt_listing_for_template(
                draft, template_key, vision_config,
                source_file=txt_path_for_vision.name if txt_path_for_vision else "publication_copy_adapter",
            )
            timings["template_adaptation_seconds"] = round(time.monotonic() - phase_started, 3)
            # TXT 是商品事实字段唯一来源，图片分类不得覆盖标题、关键词或规格字段。
            image_results = vision.get("images") if isinstance(vision.get("images"), list) else []
            _apply_visual_asset_classification(draft, image_results, sku_candidates)
            if unified:
                from app.product_preparation import bind_preparation

                bind_preparation(draft)
            if vision.get("same_subject") is False:
                draft.conflicts.append("视觉识别发现多种商品主体，请拆分或人工确认图片归属")
            # 解析包含外部调用，结束时必须重新锁批次。运行请求使用同一行锁，
            # 因此不可能一边固化执行输入、一边向批次追加迟到商品。
            batch = db.scalar(
                select(BatchRecord)
                .where(BatchRecord.id == record.batch_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            if batch is None or batch.status in {BatchStatus.QUEUED.value, BatchStatus.RUNNING.value}:
                timings["total_seconds"] = round(time.monotonic() - started_at, 3)
                record.summary = {**(record.summary or {}), "timings": timings}
                record.status = "failed"
                record.error_code = "BATCH_ALREADY_RUNNING"
                record.error_message = "批次已进入执行流程，本次解析结果未追加；请在新批次中重新导入"
                db.commit()
                return
            product = _save_product(db, record.batch_id, draft, input_hash=content_sha256)
            required_fields = _import_summary_required_fields(draft, template_key)
            timings["total_seconds"] = round(time.monotonic() - started_at, 3)
            record.summary = {
                **(record.summary or {}), "product_ids": [str(product.id)],
                "image_count": len(draft.assets), "vision": vision,
                "light_model": light_model_audit,
                "publication_copy_adapter": publication_copy_adapter,
                "timings": timings,
                "detected_fields": [name for name, value in required_fields.items() if value not in (None, "")],
                "missing_fields": [name for name, value in required_fields.items() if value in (None, "")],
                "requires_review": bool(vision.get("requires_review") or draft.conflicts or any(value in (None, "") for value in required_fields.values())),
            }
            detected_fields = record.summary["detected_fields"]
            if not detected_fields:
                record.status = "failed"
                record.error_code = "NO_TXT_FIELDS"
                record.error_message = "TXT 未提供任何可填充字段；图片分类结果仅供人工确认"
            elif vision.get("requires_review"):
                record.status = "completed"
                record.error_code = "VISION_REVIEW_REQUIRED"
                main_status = (vision.get("main_image_generation") or {}).get("status")
                record.error_message = {
                    "failed": "白底主图生成失败，已保留商品字段和原图；请检查图片服务或补传主图",
                    "generated": "已补生成白底主图，请核对主体完整性、配色和文字移除结果后保存",
                    "reference_review_required": "缺少合格白底主图，且未确认可用的完整商品参考图，请人工确认后补图",
                }.get(main_status, "图片分类已完成，但低置信度或同主体判断需要人工确认")
            else:
                record.status = "completed"
                record.error_code = None
                record.error_message = None
            db.commit()
            logger.info("import completed import_id=%s timings=%s", import_id, json.dumps(timings))
        except ImageGenerationCancelled:
            db.rollback()
            db.refresh(record)
            record.status = "cancelled"
            record.next_retry_at = None
            record.error_code = "PRODUCT_PROCESSING_CANCELLED"
            record.error_message = "商品处理已取消，结果不会回填"
            db.commit()
        except VisionRateLimited as error:
            db.refresh(record)
            if record.status == "cancelled":
                return
            # 首次视觉识别限流是可恢复状态，保留文件和记录，等待维护扫描重新入队。
            timings["total_seconds"] = round(time.monotonic() - started_at, 3)
            record.summary = {**(record.summary or {}), "timings": timings}
            record.retry_count += 1
            if record.retry_count >= max(1, get_settings().max_rate_limit_retries):
                record.status = "failed"
                record.next_retry_at = None
                record.error_code = "VISION_RATE_LIMIT_EXHAUSTED"
                record.error_message = "视觉服务限流重试次数已耗尽"
            else:
                record.status = "waiting_rate_limit"
                record.next_retry_at = _utc_now() + timedelta(seconds=error.retry_after)
                record.error_code = error.code
                record.error_message = str(error)[:1000]
            db.commit()
            logger.warning("import rate limited import_id=%s timings=%s", import_id, json.dumps(timings))
            if record.status == "waiting_rate_limit":
                raise
        except Exception as error:
            db.rollback()
            db.refresh(record)
            if record.status == "cancelled":
                return
            timings["total_seconds"] = round(time.monotonic() - started_at, 3)
            record.summary = {**(record.summary or {}), "timings": timings}
            record.status = "failed"
            record.error_code = str(error).split(":", 1)[0][:100]
            record.error_message = str(error)[:1000]
            db.commit()
            logger.exception("import failed import_id=%s timings=%s", import_id, json.dumps(timings))
            # 数据或文件校验错误不可恢复，不交给 Dramatiq 自动重试。
        finally:
            if lock_acquired and lock_key is not None and lock_connection is not None:
                try:
                    lock_connection.execute(text("SELECT pg_advisory_unlock(:key)"), {"key": lock_key})
                    lock_connection.commit()
                except Exception:
                    # 连接关闭时 PostgreSQL 也会自动释放会话级 advisory lock。
                    lock_connection.rollback()
                finally:
                    lock_connection.close()


_STAGES: list[tuple[str, ProductStatus]] = [
    ("collect_candidates", ProductStatus.COLLECTING),
    ("rank_candidates", ProductStatus.RANKING),
    ("generate_copy", ProductStatus.GENERATING_COPY),
    ("generate_images", ProductStatus.GENERATING_IMAGES),
    ("upload_assets", ProductStatus.UPLOADING_ASSETS),
    ("export_product", ProductStatus.EXPORTING),
]


def _stages_for_template(template_key: str) -> list[tuple[str, ProductStatus]]:
    """妙手直接使用确认表单，不进入 Amazon Listing 文案生成阶段。"""

    if template_key in {"douyin-miaoshou-v1", "miaoshou-crossborder-v1"}:
        return [stage for stage in _STAGES if stage[0] != "generate_copy"]
    if template_key == "amazon-us-v1":
        return _STAGES
    raise ValueError(f"UNSUPPORTED_PLATFORM_TEMPLATE: {template_key}")


_STAGE_HANDLERS = {
    "collect_candidates": collect_candidates,
    "rank_candidates": rank_candidates,
    "generate_copy": generate_copy,
    "generate_images": generate_images,
    "upload_assets": upload_assets,
    "export_product": export_product,
}


class PermanentPipelineError(RuntimeError):
    """表示重试无法修复的业务门禁失败。"""


def _stage_idempotency_key(
    product_id: str,
    version: int,
    stage_name: str,
    config_version: str,
    image_text_language: ImageTextLanguage | str,
    product_source: ProductSourceKind | str = ProductSourceKind.AMAZON,
    template_key: str = "amazon-us-v1",
) -> str:
    """来源、生成语言和发布模板各自参与 worker 阶段复用判断。"""

    from app.generation.profiles import image_profile

    payload = json.dumps({
        "product_id": product_id,
        "version": version,
        "stage": stage_name,
        "config": config_version,
        "product_source": ProductSourceKind(product_source).value,
        "image_text_language": ImageTextLanguage(image_text_language).value,
        "template_key": template_key,
        "image_strategy": image_profile(template_key, image_text_language).version
        if stage_name == "generate_images" else None,
    }, sort_keys=True).encode()
    return hashlib.sha256(payload).hexdigest()


def _generated_role(slot: str) -> AssetRole:
    """把配置化生图槽位映射到前端稳定图片角色。"""

    if slot == "00_product_main_plain":
        return AssetRole.GENERATED_MAIN_PLAIN
    if slot == "00_product_main_text":
        return AssetRole.GENERATED_MAIN_TEXT
    return AssetRole.DETAIL


def _apply_stage_data(db, product: ProductRecord, stage_name: str, data: dict) -> None:
    """把真实阶段输出同步回商品快照和资产表。"""

    from app.api.service import sync_product_children

    draft = ProductDraft.model_validate(product.draft)
    changed = False
    if stage_name == "collect_candidates" and data.get("prepared_draft"):
        updated = ProductDraft.model_validate(data["prepared_draft"])
        if updated.id != draft.id or updated.version != draft.version:
            raise ValueError("后台文案版本与确认版本不一致")
        updated.status = draft.status
        draft = updated
        changed = True
    elif stage_name == "generate_copy":
        if "_preparation" in draft.form_data:
            # Prepared publication is already validated; do not rewrite it from a seed rendering.
            return
        listing = data.get("listing") or {}
        draft.listing.english_title = SourceField(
            value=str(listing.get("title") or ""), source=FieldSource.LLM,
            confidence=1.0, confirmed=True,
        )
        bullets = list(listing.get("bullet_points") or [])[:5]
        while len(bullets) < 5:
            bullets.append("")
        draft.listing.bullet_points = [
            SourceField(value=str(value), source=FieldSource.LLM, confidence=1.0, confirmed=True)
            for value in bullets
        ]
        draft.listing.description = SourceField(
            value=str(listing.get("description") or ""), source=FieldSource.LLM,
            confidence=1.0, confirmed=True,
        )
        draft.listing.search_terms = SourceField(
            value=str(listing.get("search_terms") or ""), source=FieldSource.LLM,
            confidence=1.0, confirmed=True,
        )
        changed = True
    elif stage_name == "generate_images":
        for item in data.get("images", []):
            if not item.get("ok") or not item.get("output"):
                continue
            slot = str(item.get("slot") or "").strip()
            if not slot:
                continue
            path = Path(item["output"]).resolve()
            with Image.open(path) as image:
                width, height = image.size
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            existing = next(
                (asset for asset in draft.assets if asset.origin == "generated" and asset.slot == slot),
                None,
            )
            if existing is None:
                draft.assets.append(InputAsset(
                    role=_generated_role(slot), origin="generated", slot=slot, path=str(path),
                    filename=path.name, mime_type=mimetypes.guess_type(path.name)[0] or "image/jpeg",
                    width=width, height=height, sha256=digest, position=len(draft.assets),
                ))
            else:
                existing.role = _generated_role(slot)
                existing.path = str(path)
                existing.filename = path.name
                existing.mime_type = mimetypes.guess_type(path.name)[0] or "image/jpeg"
                existing.width = width
                existing.height = height
                existing.sha256 = digest
                existing.public_url = None
                existing.public_verified = False
        changed = True
    if changed:
        product.draft = draft.model_dump(mode="json")
        sync_product_children(db, product, draft)
        db.flush()
    if stage_name == "upload_assets":
        bundle = data.get("assets") or {}
        uploaded = [*(bundle.get("all_input_assets") or bundle.get("input_assets") or []), *(bundle.get("details") or [])]
        if not bundle.get("input_assets"):
            uploaded.insert(0, bundle.get("main") or {})
        records = db.scalars(select(AssetRecord).where(AssetRecord.product_id == product.id)).all()
        by_path: dict[str, list[AssetRecord]] = {}
        for record in records:
            by_path.setdefault(str(Path(record.storage_path).resolve()), []).append(record)
        for item in uploaded:
            local_path = item.get("local_path")
            matches = by_path.get(str(Path(local_path).resolve()), []) if local_path else []
            # Prepared main images can share a file with a generated slot.
            for record in matches:
                if item.get("slot"):
                    if record.slot != item["slot"]:
                        continue
                elif record.origin == "generated" or record.role != item.get("role"):
                    continue
                record.public_url = item.get("public_url")
                record.public_verified = bool(item.get("ok") and item.get("public_reachable"))


def _verified_asset_urls(records: list[AssetRecord]) -> VerifiedAssetUrls:
    """按商品聚合已验证 URL，同时保留未上传成功的规格图片请求状态。"""

    verified = [item for item in records if item.public_verified and item.public_url]
    variant_roles = {"sku", "spec_1_image", "spec_2_image", "spec_3_image"}
    general_verified = [
        item for item in verified
        if item.role not in {*variant_roles, "style_reference"}
    ]
    # 通用轮播和详情共用去重顺序，SKU/规格图片只能进入各自的 SKU 槽位。
    unique_verified: list[AssetRecord] = []
    seen_urls: set[str] = set()
    for item in general_verified:
        url = str(item.public_url)
        if url in seen_urls:
            continue
        seen_urls.add(url)
        unique_verified.append(item)
    main_record = next(
        (item for item in unique_verified if item.role == "main"),
        None,
    )
    ordered_records = [item for item in unique_verified if item is not main_record]
    if main_record is not None:
        ordered_records.insert(0, main_record)
    ordered_urls = tuple(str(item.public_url) for item in ordered_records)
    main = str(main_record.public_url) if main_record is not None else ""
    sku_by_id = {
        str(item.sku_id): str(item.public_url) for item in verified
        if item.role == "sku" and item.sku_id and item.public_url
    }
    spec_role_indices = {
        "spec_1_image": 1, "spec_2_image": 2, "spec_3_image": 3,
    }
    spec_images_by_sku: dict[str, dict[int, str]] = {}
    for item in verified:
        spec_index = spec_role_indices.get(item.role)
        if spec_index is None or not item.sku_id or not item.public_url:
            continue
        spec_images_by_sku.setdefault(str(item.sku_id), {}).setdefault(
            spec_index, str(item.public_url),
        )
    spec_requested_by_sku: dict[str, set[int]] = {}
    for item in records:
        spec_index = spec_role_indices.get(item.role)
        if spec_index is None or not item.sku_id:
            continue
        spec_requested_by_sku.setdefault(str(item.sku_id), set()).add(spec_index)
    generated_by_slot = _generated_slot_urls(records)
    generated_paths_by_slot = {}
    for item in records:
        storage_path = str(getattr(item, "storage_path", "") or "")
        slot = str(getattr(item, "slot", "") or Path(storage_path).stem)
        if item.public_verified and item.public_url and generated_by_slot.get(slot) == str(item.public_url):
            generated_paths_by_slot[slot] = storage_path
    return VerifiedAssetUrls(
        main=main, sku_by_id=sku_by_id,
        spec_images_by_sku=spec_images_by_sku,
        spec_requested_by_sku=spec_requested_by_sku,
        generated_by_slot=generated_by_slot,
        generated_paths_by_slot=generated_paths_by_slot,
        carousel=ordered_urls, details=ordered_urls,
        verified=bool(ordered_urls and all(item.public_verified for item in ordered_records)),
    )


def _generated_slot_urls(records: list[AssetRecord]) -> dict[str, str]:
    """只返回已验证的生成槽位，避免源主图回填妙手主图。"""

    generated: dict[str, str] = {}
    for item in sorted(records, key=lambda record: (getattr(record, "position", 0), str(getattr(record, "id", "")))):
        if not item.public_verified or not item.public_url:
            continue
        storage_path = str(getattr(item, "storage_path", ""))
        persisted_slot = str(getattr(item, "slot", "") or "").strip()
        is_generated = getattr(item, "origin", "upload") == "generated"
        if not is_generated and (not storage_path or Path(storage_path).parent.name != "images"):
            continue
        slot = persisted_slot or Path(storage_path).stem
        if slot:
            generated[slot] = str(item.public_url)
    return generated


def _lock_pipeline_records(db, product_id: UUID, batch_id: UUID) -> tuple[ProductRecord | None, BatchRecord | None]:
    """按 API 相同顺序锁定批次和商品，并丢弃跨外部调用保留的旧快照。"""

    batch = db.scalar(
        select(BatchRecord)
        .where(BatchRecord.id == batch_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    product = db.scalar(
        select(ProductRecord)
        .where(ProductRecord.id == product_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    return product, batch


def _finish_cancelled_stage(db, step, attempt_record) -> None:
    """结束取消时仍在途的阶段审计，禁止恢复扫描把它再次投递。"""

    now = _utc_now()
    if step is not None and step.status in {"pending", "running"}:
        step.status = "cancelled"
        step.finished_at = now
        step.error_code = "TASK_CANCELLED"
        step.error_message = "任务在阶段执行期间被取消"
    if attempt_record is not None and attempt_record.status in {"running", "waiting_rate_limit"}:
        attempt_record.status = "cancelled"
        attempt_record.lease_expires_at = None
        attempt_record.error = {"type": "TASK_CANCELLED", "message": "任务在阶段执行期间被取消"}
    db.commit()


def _export_xiaohongshu_artifacts(db, batch, drafts, asset_records, extra_issues):
    """A secondary export must not change the processing or Douyin result."""
    from app.export.xiaohongshu import (
        REPORT_NAME, export_xiaohongshu, local_generated_assets, settings_for_batch,
    )

    output = get_settings().storage_root / "batches" / str(batch.id) / "artifacts" / "xiaohongshu"
    try:
        report = export_xiaohongshu(
            drafts, {key: local_generated_assets(records) for key, records in asset_records.items()},
            output, settings_for_batch(batch), extra_issues=extra_issues,
        )
    except Exception:
        import logging

        logging.getLogger(__name__).exception("Xiaohongshu export failed for batch %s", batch.id)
        report = {"status": "failed", "packages": [], "ready_count": 0,
                  "issues": [{"product_id": None, "messages": ["小红书打包失败，请重新导出或查看服务日志"]}]}
        save_json(output / REPORT_NAME, report)
    specs = [("xiaohongshu_report", output / REPORT_NAME, "application/json")]
    specs.extend((f"xiaohongshu_package_{index:03d}", Path(item["path"]), "application/zip")
                 for index, item in enumerate(report["packages"], start=1))
    kinds = {kind for kind, _, _ in specs}
    db.execute(delete(ArtifactRecord).where(
        ArtifactRecord.batch_id == batch.id, ArtifactRecord.kind.like("xiaohongshu_%"),
        ArtifactRecord.kind.not_in(kinds),
    ))
    for kind, path, mime in specs:
        record = db.scalar(select(ArtifactRecord).where(ArtifactRecord.batch_id == batch.id, ArtifactRecord.kind == kind))
        if record is None:
            record = ArtifactRecord(batch_id=batch.id, kind=kind)
            db.add(record)
        record.storage_path = str(path.resolve())
        record.filename = path.name
        record.mime_type = mime
        record.sha256 = hashlib.sha256(path.read_bytes()).hexdigest()
    return report


def _export_finished_batch(db, batch: BatchRecord) -> set[str] | None:
    """所有商品进入终态后按模板幂等生成发布产物。"""

    products = db.scalars(
        select(ProductRecord)
        .where(ProductRecord.batch_id == batch.id)
        .order_by(ProductRecord.created_at, ProductRecord.id)
    ).all()
    terminal = {
        ProductStatus.COMPLETED.value, ProductStatus.COMPLETED_WITH_BLOCKERS.value,
        ProductStatus.FAILED.value, ProductStatus.CANCELLED.value,
    }
    if not products or any(item.status not in terminal for item in products):
        return None
    drafts = [ProductDraft.model_validate(item.draft) for item in products]
    assets_by_product: dict[str, VerifiedAssetUrls] = {}
    asset_records: dict[str, list[AssetRecord]] = {}
    for product in products:
        records = db.scalars(select(AssetRecord).where(AssetRecord.product_id == product.id).order_by(AssetRecord.position)).all()
        assets_by_product[str(product.id)] = _verified_asset_urls(records)
        asset_records[str(product.id)] = records
    image_tasks = db.scalars(select(ImageGenerationTaskRecord).where(
        ImageGenerationTaskRecord.product_id.in_([item.id for item in products]),
    )).all()
    subject_review_issues = []
    subject_error_labels = {
        "IMAGE_SUBJECT_VALIDATION_FAILED": "主体明确不一致",
        "IMAGE_SUBJECT_VALIDATION_UNCERTAIN": "主体复核结果不确定",
        "IMAGE_SUBJECT_REVIEW_UNAVAILABLE": "主体复核服务不可用",
    }
    for task in image_tasks:
        error_code = str((task.result or {}).get("error_code") or "")
        if error_code not in subject_error_labels:
            continue
        review = (task.result or {}).get("subject_review") or {}
        subject_review_issues.append(ValidationIssue(
            level=IssueLevel.ERROR, code=error_code,
            message=(
                f"图片槽位 {task.slot} {subject_error_labels[error_code]}，已阻止该商品进入校验通过的导出文件："
                + str(review.get("reason") or task.error_message or "主体身份无法确认")
            )[:1000],
            product_id=task.product_id, field=f"assets.{task.slot}",
        ))

    output_dir = get_settings().storage_root / "batches" / str(batch.id) / "artifacts"
    platform_template = get_platform_template(batch.template_key)
    report = export_batch(
        str(batch.id), drafts, assets_by_product, output_dir,
        platform_template.template_path, platform_template.mapping_path,
        template_key=batch.template_key,
        extra_issues=subject_review_issues,
    )
    # 导出校验报告是商品是否真正可导入的唯一依据；按商品聚合错误，避免
    # worker 仅凭阶段成功就把缺少图片或事实字段的商品标为 completed。
    blocked_product_ids = {
        str(issue.get("product_id"))
        for issue in report.get("issues", [])
        if issue.get("level") == "error" and issue.get("product_id")
    }
    is_miaoshou = batch.template_key in {"douyin-miaoshou-v1", "miaoshou-crossborder-v1"}
    artifact_specs = [
        ("batch_import_ready", Path(report["artifacts"]["ready"]), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"),
        ("batch_full_draft", Path(report["artifacts"]["full"]), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"),
        ("batch_validation_report", Path(report["artifacts"]["report"]), "application/json"),
    ]
    if is_miaoshou:
        # 妙手不生成单商品 Amazon 文件与优化文案。
        db.execute(delete(ArtifactRecord).where(
            ArtifactRecord.batch_id == batch.id,
            ArtifactRecord.kind.in_({
                "product_excel", "optimized_copy",
            }),
        ))
    for kind, path, mime in artifact_specs:
        exists = db.scalar(select(ArtifactRecord).where(ArtifactRecord.batch_id == batch.id, ArtifactRecord.kind == kind))
        if exists:
            exists.storage_path = str(path.resolve())
            exists.filename = path.name
            exists.mime_type = mime
            exists.sha256 = hashlib.sha256(path.read_bytes()).hexdigest()
        else:
            db.add(ArtifactRecord(
                batch_id=batch.id, kind=kind, storage_path=str(path.resolve()), filename=path.name,
                mime_type=mime, sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
            ))

    db.execute(delete(ValidationIssueRecord).where(ValidationIssueRecord.batch_id == batch.id))
    for issue in report.get("issues", []):
        db.add(ValidationIssueRecord(
            batch_id=batch.id,
            product_id=UUID(issue["product_id"]) if issue.get("product_id") else None,
            level=str(issue.get("level") or "error"), code=str(issue.get("code") or "EXPORT_BLOCKER"),
            message=str(issue.get("message") or "导出阻塞"), sku=issue.get("sku"),
            field=issue.get("field"), excel_row=issue.get("excel_row"),
        ))

    if is_miaoshou:
        if batch.template_key == "miaoshou-crossborder-v1":
            return blocked_product_ids
        try:
            # A savepoint isolates secondary packaging/DB failures from the Douyin export.
            with db.begin_nested():
                _export_xiaohongshu_artifacts(db, batch, drafts, asset_records, subject_review_issues)
                db.flush()
        except Exception:
            import logging

            logging.getLogger(__name__).exception("Secondary Xiaohongshu export failed for batch %s", batch.id)
            try:
                from app.export.xiaohongshu import REPORT_NAME

                save_json(output_dir / "xiaohongshu" / REPORT_NAME, {
                    "status": "failed", "packages": [], "ready_count": 0,
                    "issues": [{"product_id": None, "messages": ["小红书产物发布失败，请重新导出或查看服务日志"]}],
                })
            except OSError:
                logging.getLogger(__name__).exception("Cannot publish Xiaohongshu failure report for batch %s", batch.id)
        return blocked_product_ids

    # Amazon 单商品文件沿用相同校验逻辑，每个文件包含该商品全部 SKU。
    for draft in drafts:
        product_dir = output_dir / "products" / str(draft.id)
        single = export_batch(
            str(draft.id), [draft], assets_by_product, product_dir,
            platform_template.template_path, platform_template.mapping_path,
            template_key=batch.template_key,
            extra_issues=[
                issue for issue in subject_review_issues
                if issue.product_id == draft.id
            ],
        )
        path = Path(single["artifacts"]["full"])
        exists = db.scalar(select(ArtifactRecord).where(
            ArtifactRecord.product_id == draft.id, ArtifactRecord.kind == "product_excel",
        ))
        if not exists:
            db.add(ArtifactRecord(
                batch_id=batch.id, product_id=draft.id, kind="product_excel",
                storage_path=str(path.resolve()), filename="批量导入结果.xlsx",
                mime_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
            ))
        else:
            exists.storage_path = str(path.resolve())
            exists.filename = "批量导入结果.xlsx"
            exists.mime_type = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
            exists.sha256 = hashlib.sha256(path.read_bytes()).hexdigest()
        copy_path = product_dir / "优化文案.txt"
        title_heading = "【英文标题】"
        title_value = draft.listing.english_title.value
        atomic_write_text(copy_path, "\n\n".join([
            title_heading + "\n" + str(title_value or ""),
            "【五点描述】\n" + "\n".join(
                f"{index}. {item.value or ''}" for index, item in enumerate(draft.listing.bullet_points, 1)
            ),
            "【产品描述】\n" + str(draft.listing.description.value or ""),
            "【搜索词】\n" + str(draft.listing.search_terms.value or ""),
        ]))
        copy_artifact = db.scalar(select(ArtifactRecord).where(
            ArtifactRecord.product_id == draft.id, ArtifactRecord.kind == "optimized_copy",
        ))
        if copy_artifact:
            copy_artifact.storage_path = str(copy_path.resolve())
            copy_artifact.sha256 = hashlib.sha256(copy_path.read_bytes()).hexdigest()
        else:
            db.add(ArtifactRecord(
                batch_id=batch.id, product_id=draft.id, kind="optimized_copy",
                storage_path=str(copy_path.resolve()), filename="优化文案.txt",
                mime_type="text/plain; charset=utf-8",
                sha256=hashlib.sha256(copy_path.read_bytes()).hexdigest(),
            ))
    return blocked_product_ids


def finalize_batch_if_terminal(db, batch_id: UUID) -> bool:
    """在批次锁内收口所有终态商品；可由任意终态分支重复调用。"""

    batch = db.scalar(
        select(BatchRecord)
        .where(BatchRecord.id == batch_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if batch is None:
        return False
    products = db.scalars(
        select(ProductRecord)
        .where(ProductRecord.batch_id == batch_id)
        .order_by(ProductRecord.created_at, ProductRecord.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).all()
    terminal = {
        ProductStatus.COMPLETED.value, ProductStatus.COMPLETED_WITH_BLOCKERS.value,
        ProductStatus.FAILED.value, ProductStatus.CANCELLED.value,
    }
    product_statuses = [ProductStatus(item.status) for item in products]
    if _batch_cancelled(batch):
        batch.status = BatchStatus.CANCELLED.value
        return bool(products) and all(item.status in terminal for item in products)
    if not products or any(item.status not in terminal for item in products):
        if products:
            batch.status = (
                BatchStatus.CANCELLED.value if _batch_cancelled(batch)
                else aggregate_batch_status(product_statuses).value
            )
        return False
    blocked_ids = _export_finished_batch(db, batch)
    if blocked_ids is None:
        return False
    blocked_uuid_ids = {UUID(value) for value in blocked_ids}
    for item in products:
        if item.status == ProductStatus.COMPLETED.value and item.id in blocked_uuid_ids:
            item.status = ProductStatus.COMPLETED_WITH_BLOCKERS.value
            draft = ProductDraft.model_validate(item.draft)
            draft.status = ProductStatus.COMPLETED_WITH_BLOCKERS
            item.draft = draft.model_dump(mode="json")
        elif item.status == ProductStatus.COMPLETED_WITH_BLOCKERS.value and item.id not in blocked_uuid_ids:
            item.status = ProductStatus.COMPLETED.value
            draft = ProductDraft.model_validate(item.draft)
            draft.status = ProductStatus.COMPLETED
            item.draft = draft.model_dump(mode="json")
    batch.status = (
        BatchStatus.CANCELLED.value if _batch_cancelled(batch)
        else aggregate_batch_status([ProductStatus(item.status) for item in products]).value
    )
    return True


def _use_retry_budget(product: ProductRecord, kind: str, maximum_retries: int) -> bool:
    state = dict(product.retry_state or {})
    state[kind] = int(state.get(kind, 0)) + 1
    product.retry_state = state
    return state[kind] <= maximum_retries


def _dispatch_image_generation_tasks(db, product, step, attempt_record, context) -> None:
    """Persist one durable task per configured image slot before publishing any message."""

    from app.generation.profiles import image_profile

    profile = image_profile(context.template_key, context.image_text_language)
    existing = {
        item.slot: item for item in db.scalars(select(ImageGenerationTaskRecord).where(
            ImageGenerationTaskRecord.step_id == step.id,
        )).all()
    }
    ordered_tasks: list[ImageGenerationTaskRecord] = []
    for position, slot_spec in enumerate(profile.slots):
        task = existing.get(slot_spec.slot)
        if task is None:
            task = ImageGenerationTaskRecord(
                product_id=product.id, step_id=step.id, slot=slot_spec.slot,
                position=position, status="blocked",
            )
            db.add(task)
            db.flush()
        elif (
            task.status == "failed"
            and (task.result or {}).get("error_code") == "IMAGE_SUBJECT_REVIEW_UNAVAILABLE"
            and (task.result or {}).get("ok") is True
            and Path(str((task.result or {}).get("output") or "")).is_file()
        ):
            # A service outage is not an image defect; retain the human-review gate.
            pass
        elif task.status != "succeeded":
            task.status = "blocked"
            task.dispatch_token = None
            task.error_message = None
        ordered_tasks.append(task)
    dispatches: list[tuple[str, str]] = []
    next_task = next((item for item in ordered_tasks if item.status == "blocked"), None)
    if next_task is None:
        review_dispatch = _queue_product_subject_review(db, product, step, ordered_tasks)
        resume_product = False
        if review_dispatch is None:
            resume_product = _finish_image_generation_stage(db, product, step, ordered_tasks)
        db.commit()
        if review_dispatch is not None:
            review_product_generated_subjects.send(*review_dispatch)
        elif resume_product:
            dispatch_queued_product(product.id)
        return
    if next_task is not None:
        next_task.status = "queued"
        next_task.dispatch_token = uuid4().hex
        dispatches.append((str(next_task.id), next_task.dispatch_token))
    attempt_record.status = "waiting_children"
    attempt_record.lease_expires_at = None
    product.stage_snapshot = {
        **(getattr(product, "stage_snapshot", None) or {}),
        "stage": "generate_images", "state": "queued_slots", "progress": 0,
        "completed_image_slots": sum(item.status == "succeeded" for item in existing.values()),
        "total_image_slots": profile.expected_count, "updated_at": _utc_now().isoformat(),
    }
    db.commit()
    for task_id, token in dispatches:
        run_image_generation_slot.send(task_id, token)


@dramatiq.actor(
    queue_name="pipeline", max_retries=0, min_backoff=5000, max_backoff=60000,
    throws=(PermanentPipelineError,),
    time_limit=90 * 60 * 1000,
)
def run_product(product_id: str, dispatch_token: str | None = None) -> None:
    """按阶段推进单个商品；成功记录存在时直接复用。"""

    with SessionLocal() as db, ExitStack() as lock_stack:
        product = db.get(ProductRecord, UUID(product_id))
        if not product or product.status != ProductStatus.QUEUED.value or not dispatch_token:
            return
        batch = db.get(BatchRecord, product.batch_id)
        batch_id = product.batch_id
        lock_key = None
        lock_held = False
        lock_connection = None
        if db.bind and db.bind.dialect.name == "postgresql":
            lock_key = int.from_bytes(product.id.bytes[:8], byteorder="big", signed=True)
            # Session.commit() 会归还连接池连接；会话锁必须固定在独立 Connection 上。
            lock_connection = db.bind.connect()
            lock_stack.callback(lock_connection.close)
            if not lock_connection.scalar(text("SELECT pg_try_advisory_lock(:key)"), {"key": lock_key}):
                return
            lock_connection.commit()
            lock_held = True

        def release_product_lock() -> None:
            nonlocal lock_held
            if lock_held and lock_key is not None and lock_connection is not None:
                try:
                    lock_connection.execute(text("SELECT pg_advisory_unlock(:key)"), {"key": lock_key})
                    lock_connection.commit()
                finally:
                    lock_held = False

        # 显式返回/异常分支会提前释放；兜底回调覆盖提交或状态回写本身失败的情况。
        lock_stack.callback(release_product_lock)

        product, batch = _lock_pipeline_records(db, product.id, batch_id)
        if (
            product is None or product.status != ProductStatus.QUEUED.value
            or product.dispatch_token != dispatch_token or _batch_cancelled(batch)
        ):
            if product is not None and _batch_cancelled(batch):
                _cancel_product_record(product)
                db.commit()
            return
        product.dispatch_token = None
        product.dispatch_expires_at = None

        def refresh_locked_records() -> bool:
            nonlocal product, batch
            product, batch = _lock_pipeline_records(db, product.id, batch_id)
            if product is not None and _batch_cancelled(batch):
                _cancel_product_record(product)
            return (
                product is None or product.status == ProductStatus.CANCELLED.value
                or _batch_cancelled(batch)
            )

        def commit_terminal_state() -> None:
            """先持久化商品终态，再在新事务中竞争批次最终导出锁。"""

            db.commit()
            finalize_batch_if_terminal(db, batch_id)
            db.commit()

        step = None
        attempt_record = None
        try:
            from app.pipeline.reference_retry import apply_reference_retry

            apply_reference_retry(
                db, product,
                get_settings().storage_root / "batches" / str(product.batch_id) / "pipeline" / "products" / str(product.id),
            )
            template_key = batch.template_key if batch else "amazon-us-v1"
            for stage_name, product_status in _stages_for_template(template_key):
                step = None
                attempt_record = None
                if refresh_locked_records():
                    break
                config_version = batch.config_version if batch else "v1"
                image_text_language = (
                    ImageTextLanguage(batch.image_text_language)
                    if batch else ImageTextLanguage.EN
                )
                product_source = ProductSourceKind(
                    getattr(batch, "product_source", ProductSourceKind.AMAZON.value)
                ) if batch else ProductSourceKind.AMAZON
                key = _stage_idempotency_key(
                    product_id, product.version, stage_name,
                    config_version, image_text_language, product_source, template_key,
                )
                existing = db.scalar(select(PipelineStepRecord).where(
                    PipelineStepRecord.product_id == product.id,
                    PipelineStepRecord.name == stage_name,
                    PipelineStepRecord.idempotency_key == key,
                ))
                if existing and existing.status == "succeeded":
                    continue
                if existing and existing.status == "pending":
                    deferred_attempt = db.scalar(select(JobAttemptRecord).where(
                        JobAttemptRecord.step_id == existing.id,
                        JobAttemptRecord.status == "waiting_rate_limit",
                        JobAttemptRecord.lease_expires_at > _utc_now(),
                    ).order_by(JobAttemptRecord.attempt.desc()))
                    if deferred_attempt is not None:
                        release_product_lock()
                        return
                step = existing or PipelineStepRecord(
                    product_id=product.id, name=stage_name, status="pending",
                    attempt=0, idempotency_key=key, config_version=config_version,
                )
                if not existing:
                    db.add(step)
                db.flush()
                # 每次实际执行都留下 attempt 审计记录，支持失败重试和耗时排查。
                attempt_record = JobAttemptRecord(
                    step_id=step.id, attempt=step.attempt + 1, status="running",
                    worker_id=socket.gethostname(), lease_expires_at=_utc_now() + timedelta(hours=2),
                )
                db.add(attempt_record)
                step.status = "running"
                step.attempt += 1
                step.started_at = _utc_now()
                step.finished_at = None
                step.duration_seconds = None
                step.error_code = None
                step.error_message = None
                product.status = product_status.value
                product.stage_snapshot = {
                    **(getattr(product, "stage_snapshot", None) or {}),
                    "stage": stage_name,
                    "state": "starting",
                    "progress": 0,
                    "updated_at": _utc_now().isoformat(),
                }
                draft = ProductDraft.model_validate(product.draft)
                draft.status = product_status
                draft.last_error = None
                product.draft = draft.model_dump(mode="json")
                if batch:
                    # 阶段启动即更新批次为 running，前端轮询/SSE 可立即展示真实进度。
                    statuses = [ProductStatus(value) for value in db.scalars(
                        select(ProductRecord.status).where(ProductRecord.batch_id == batch.id)
                    ).all()]
                    batch.status = aggregate_batch_status(statuses).value
                db.commit()

                # 阶段状态在外部调用前后分开提交，进程中断后恢复扫描可以识别孤儿 running。
                current_draft = ProductDraft.model_validate(product.draft)
                def cancellation_requested() -> bool:
                    status = db.scalar(select(ProductRecord.status).where(ProductRecord.id == product.id))
                    cancel_requested_at = db.scalar(select(BatchRecord.cancel_requested_at).where(
                        BatchRecord.id == batch_id,
                    ))
                    return status == ProductStatus.CANCELLED.value or cancel_requested_at is not None

                def report_progress(snapshot: dict[str, object]) -> None:
                    if cancellation_requested():
                        raise RuntimeError("任务已取消")
                    product.stage_snapshot = {
                        **(getattr(product, "stage_snapshot", None) or {}),
                        **snapshot,
                        "stage": stage_name,
                        "updated_at": _utc_now().isoformat(),
                    }
                    db.commit()

                context = context_from_product(
                    current_draft,
                    get_settings().storage_root / "batches" / str(product.batch_id) / "pipeline" / "products" / str(product.id),
                    config_version=config_version,
                    product_source=product_source,
                    image_text_language=image_text_language,
                    template_key=template_key,
                    progress_callback=report_progress if stage_name in {"collect_candidates", "generate_images"} else None,
                    cancel_check=cancellation_requested if stage_name in {"collect_candidates", "generate_images"} else None,
                    allow_pending_preparation=stage_name == "collect_candidates",
                )
                if (
                    stage_name == "generate_images" and db.bind and db.bind.dialect.name == "postgresql"
                    and not context.service_options.offline
                ):
                    _dispatch_image_generation_tasks(db, product, step, attempt_record, context)
                    release_product_lock()
                    return
                result = _STAGE_HANDLERS[stage_name](context)
                # 外部调用期间可能收到取消。重新按固定顺序加行锁后再写阶段结果，
                # 保证取消快照不会被进入外部调用前的旧 draft 覆盖。
                if refresh_locked_records():
                    _finish_cancelled_stage(db, step, attempt_record)
                    finalize_batch_if_terminal(db, batch_id)
                    db.commit()
                    break
                if stage_name == "collect_candidates" and result.data.get("prepared_draft"):
                    _apply_stage_data(db, product, stage_name, result.data)
                if result.status == StepStatus.FAILED:
                    messages = "; ".join(issue.message for issue in result.issues) or "阶段执行失败"
                    permanent_codes = {
                        "TOP10_INCOMPLETE", "INPUT_FILE_MISSING", "INVALID_IMAGE",
                        "IMAGE_GENERATION_FAILED", "IMAGE_MODEL_UNAVAILABLE", "IMAGE_GENERATION_REQUEST_FAILED",
                        "IMAGE_ENDPOINT_NOT_FOUND",
                        "PREPARATION_PUBLICATION_PENDING",
                    }
                    error_type = PermanentPipelineError if any(issue.code in permanent_codes for issue in result.issues) else RuntimeError
                    raise error_type(messages)
                if stage_name != "collect_candidates" or not result.data.get("prepared_draft"):
                    _apply_stage_data(db, product, stage_name, result.data)
                if stage_name == "generate_images":
                    product.stage_snapshot = {
                        **(getattr(product, "stage_snapshot", None) or {}),
                        "stage": stage_name, "progress": 100,
                        "current_image_slot": None,
                        "state": "completed", "updated_at": _utc_now().isoformat(),
                    }
                step.status = "succeeded"
                step.error_code = None
                step.error_message = None
                step.finished_at = _utc_now()
                step.duration_seconds = (step.finished_at - step.started_at).total_seconds()
                attempt_record.status = "succeeded"
                attempt_record.lease_expires_at = None
                db.commit()
        except TimeLimitExceeded:
            # Dramatiq 的时限异常继承 BaseException，不会进入普通异常分支。显式
            # 回写并释放 advisory lock，确保中断后的消息能够从当前阶段重试。
            if refresh_locked_records():
                _finish_cancelled_stage(db, step, attempt_record)
                finalize_batch_if_terminal(db, batch_id)
                db.commit()
                release_product_lock()
                return
            message = "商品流水线超过 worker 执行时限，已从当前阶段重新排队"
            if step is not None and step.status == "running":
                step.status = "failed"
                step.error_code = "PIPELINE_WORKER_TIME_LIMIT"
                step.error_message = message
                step.finished_at = _utc_now()
            if attempt_record is not None and attempt_record.status == "running":
                attempt_record.status = "failed"
                attempt_record.lease_expires_at = None
                attempt_record.error = {"type": "PIPELINE_WORKER_TIME_LIMIT", "message": message}
            retry_allowed = _use_retry_budget(product, "pipeline", 3)
            product.status = ProductStatus.QUEUED.value if retry_allowed else ProductStatus.FAILED.value
            product.dispatch_expires_at = _utc_now() + timedelta(seconds=60) if retry_allowed else None
            draft = ProductDraft.model_validate(product.draft)
            draft.status = ProductStatus(product.status)
            draft.last_error = message
            product.draft = draft.model_dump(mode="json")
            if batch:
                statuses = [ProductStatus(value) for value in db.scalars(
                    select(ProductRecord.status).where(ProductRecord.batch_id == batch.id)
                ).all()]
                batch.status = aggregate_batch_status(statuses).value
            commit_terminal_state()
            release_product_lock()
            return
        except VisionRateLimited as error:
            # 限流不能让商品变成永久失败；下次 worker 扫描会从当前阶段恢复。
            if refresh_locked_records():
                _finish_cancelled_stage(db, step, attempt_record)
                finalize_batch_if_terminal(db, batch_id)
                db.commit()
                release_product_lock()
                return
            if not _use_retry_budget(product, "rate_limit", max(1, get_settings().max_rate_limit_retries) - 1):
                step.status = "failed"
                step.error_code = "VISION_RATE_LIMIT_EXHAUSTED"
                step.error_message = "视觉服务限流重试次数已耗尽"
                step.finished_at = _utc_now()
                if attempt_record is not None:
                    attempt_record.status = "failed"
                    attempt_record.lease_expires_at = None
                    attempt_record.error = {
                        "type": "VISION_RATE_LIMIT_EXHAUSTED",
                        "message": "视觉服务限流重试次数已耗尽",
                    }
                product.status = ProductStatus.FAILED.value
                draft = ProductDraft.model_validate(product.draft)
                draft.status = ProductStatus.FAILED
                draft.last_error = "视觉服务限流重试次数已耗尽"
                product.draft = draft.model_dump(mode="json")
                if batch:
                    statuses = [ProductStatus(value) for value in db.scalars(
                        select(ProductRecord.status).where(ProductRecord.batch_id == batch.id)
                    ).all()]
                    batch.status = aggregate_batch_status(statuses).value
                commit_terminal_state()
                release_product_lock()
                return
            if step is not None:
                step.status = "pending"
                step.error_code = error.code
                step.error_message = str(error)[:1000]
                step.finished_at = None
            if attempt_record is not None:
                attempt_record.status = "waiting_rate_limit"
                attempt_record.lease_expires_at = _utc_now() + timedelta(seconds=error.retry_after)
                attempt_record.error = {"type": error.code, "message": str(error)[:1000]}
            product.status = ProductStatus.QUEUED.value
            draft = ProductDraft.model_validate(product.draft)
            draft.status = ProductStatus.QUEUED
            draft.last_error = str(error)[:1000]
            product.draft = draft.model_dump(mode="json")
            if batch:
                statuses = [ProductStatus(value) for value in db.scalars(
                    select(ProductRecord.status).where(ProductRecord.batch_id == batch.id)
                ).all()]
                batch.status = aggregate_batch_status(statuses).value
            db.commit()
            release_product_lock()
            return
        except ExternalReferenceUnavailable as error:
            if refresh_locked_records():
                _finish_cancelled_stage(db, step, attempt_record)
                finalize_batch_if_terminal(db, batch_id)
                db.commit()
                release_product_lock()
                return
            retry_allowed = _use_retry_budget(product, "external_reference", 1)
            if step is not None and attempt_record is not None and step.name == "generate_images" and retry_allowed:
                retry_at = _utc_now() + timedelta(seconds=60)
                step.status = "pending"
                step.error_code = error.code
                step.error_message = str(error)[:1000]
                step.finished_at = None
                attempt_record.status = "waiting_rate_limit"
                attempt_record.lease_expires_at = retry_at
                attempt_record.error = {"type": error.code, "message": str(error)[:1000]}
                product.status = ProductStatus.QUEUED.value
                draft = ProductDraft.model_validate(product.draft)
                draft.status = ProductStatus.QUEUED
                draft.last_error = str(error)[:1000]
                product.draft = draft.model_dump(mode="json")
                if batch:
                    statuses = [ProductStatus(value) for value in db.scalars(
                        select(ProductRecord.status).where(ProductRecord.batch_id == batch.id)
                    ).all()]
                    batch.status = aggregate_batch_status(statuses).value
                db.commit()
                release_product_lock()
                return

            if step is not None:
                step.status = "failed"
                step.error_code = error.code
                step.error_message = f"单次延迟重试后仍无外部商品参考图：{str(error)}"[:1000]
                step.finished_at = _utc_now()
            if attempt_record is not None:
                attempt_record.status = "failed"
                attempt_record.lease_expires_at = None
                attempt_record.error = {"type": error.code, "message": str(error)[:1000]}
            product.status = ProductStatus.FAILED.value
            draft = ProductDraft.model_validate(product.draft)
            draft.status = ProductStatus.FAILED
            draft.last_error = str(error)[:1000]
            product.draft = draft.model_dump(mode="json")
            if batch:
                statuses = [ProductStatus(value) for value in db.scalars(
                    select(ProductRecord.status).where(ProductRecord.batch_id == batch.id)
                ).all()]
                batch.status = aggregate_batch_status(statuses).value
            commit_terminal_state()
            release_product_lock()
            return
        except Exception as error:
            # 失败阶段保留错误信息，重试时可从该阶段重新执行，而不是留下 running 孤儿记录。
            if refresh_locked_records():
                _finish_cancelled_stage(db, step, attempt_record)
                finalize_batch_if_terminal(db, batch_id)
                db.commit()
                release_product_lock()
                return
            if step is not None:
                step.status = "failed"
                step.error_code = type(error).__name__[:100]
                step.error_message = str(error)[:1000]
                step.finished_at = _utc_now()
            if attempt_record is not None:
                attempt_record.status = "failed"
                attempt_record.lease_expires_at = None
                attempt_record.error = {"type": type(error).__name__, "message": str(error)[:1000]}
            retry_allowed = not isinstance(error, PermanentPipelineError) and _use_retry_budget(product, "pipeline", 3)
            product.status = ProductStatus.QUEUED.value if retry_allowed else ProductStatus.FAILED.value
            product.dispatch_expires_at = _utc_now() + timedelta(
                seconds=min(5 * (2 ** (product.retry_state.get("pipeline", 1) - 1)), 60),
            ) if retry_allowed else None
            draft = ProductDraft.model_validate(product.draft)
            draft.status = ProductStatus(product.status)
            draft.last_error = str(error)[:1000]
            product.draft = draft.model_dump(mode="json")
            if batch:
                # 失败也要聚合回批次，避免前端 SSE 永久看到旧的 queued/running 状态。
                statuses = [ProductStatus(value) for value in db.scalars(
                    select(ProductRecord.status).where(ProductRecord.batch_id == batch.id)
                ).all()]
                batch.status = aggregate_batch_status(statuses).value
            commit_terminal_state()
            release_product_lock()
            return

        # 最终状态与批次导出也在批次锁内串行，避免最后两个商品同时导出和重复登记产物。
        if refresh_locked_records():
            release_product_lock()
            return
        if product.status != ProductStatus.CANCELLED.value and product.status != ProductStatus.FAILED.value:
            # 先进入 completed，批次导出完成后再依据报告回写 blockers。
            product.status = ProductStatus.COMPLETED.value
            draft = ProductDraft.model_validate(product.draft)
            draft.status = ProductStatus.COMPLETED
            draft.last_error = None
            product.draft = draft.model_dump(mode="json")
        commit_terminal_state()
        release_product_lock()


def _lock_image_task_records(db, task_id: UUID):
    """Lock batch, product, parent step and slot task in the same global order as cancellation."""

    task_hint = db.get(ImageGenerationTaskRecord, task_id)
    if task_hint is None:
        return None, None, None, None
    product_hint = db.get(ProductRecord, task_hint.product_id)
    if product_hint is None:
        return None, None, None, None
    batch_id = product_hint.batch_id
    step_id = task_hint.step_id
    product_id = task_hint.product_id
    db.rollback()
    batch = db.scalar(select(BatchRecord).where(BatchRecord.id == batch_id).with_for_update())
    product = db.scalar(select(ProductRecord).where(ProductRecord.id == product_id).with_for_update())
    step = db.scalar(select(PipelineStepRecord).where(PipelineStepRecord.id == step_id).with_for_update())
    task = db.scalar(select(ImageGenerationTaskRecord).where(
        ImageGenerationTaskRecord.id == task_id,
    ).with_for_update())
    return batch, product, step, task


def _lock_image_review_records(db, step_id: UUID):
    """Lock one image stage and all slot tasks in the global cancellation order."""

    step_hint = db.get(PipelineStepRecord, step_id)
    if step_hint is None:
        return None, None, None, []
    product_hint = db.get(ProductRecord, step_hint.product_id)
    if product_hint is None:
        return None, None, None, []
    batch_id = product_hint.batch_id
    product_id = product_hint.id
    db.rollback()
    batch = db.scalar(select(BatchRecord).where(BatchRecord.id == batch_id).with_for_update())
    product = db.scalar(select(ProductRecord).where(ProductRecord.id == product_id).with_for_update())
    step = db.scalar(select(PipelineStepRecord).where(PipelineStepRecord.id == step_id).with_for_update())
    tasks = db.scalars(select(ImageGenerationTaskRecord).where(
        ImageGenerationTaskRecord.step_id == step_id,
    ).order_by(ImageGenerationTaskRecord.position).with_for_update()).all()
    return batch, product, step, tasks


def _preserved_image_progress(progress: dict | None) -> dict[str, object]:
    """Keep retry/review metadata while request callbacks replace transient phases."""

    source = progress or {}
    keys = (
        "vision_transient_retries", "subject_retry_strategy",
        "subject_retry_count", "review_reason", "review_round",
        "resume_pipeline_after_retry",
        "reference_source", "reference_mode", "reference_count",
        "reference_message", "reference_fallback_reason",
    )
    return {key: source[key] for key in keys if key in source}


def _image_task_progress(task_id: UUID, snapshot: dict[str, object]) -> None:
    """Write slot progress in a short transaction so SSE can observe long HTTP calls."""

    with SessionLocal() as db:
        batch, product, _step, task = _lock_image_task_records(db, task_id)
        if task is None or task.status == "cancelled":
            from app.generation.rate_limit import ImageGenerationCancelled

            raise ImageGenerationCancelled("任务已取消")
        if product is None or product.status == ProductStatus.CANCELLED.value or _batch_cancelled(batch):
            raise ImageGenerationCancelled("任务已取消")
        slot_tasks = db.scalars(select(ImageGenerationTaskRecord).where(
            ImageGenerationTaskRecord.step_id == task.step_id,
        )).all()
        completed = sum(item.status == "succeeded" for item in slot_tasks)
        total = len(slot_tasks)
        now = _utc_now()
        previous = task.progress or {}
        same_phase = (
            previous.get("state") == snapshot.get("state")
            and previous.get("request_attempt") == snapshot.get("request_attempt")
            and previous.get("generation_round") == snapshot.get("generation_round")
        )
        task.progress = {
            **_preserved_image_progress(previous),
            **snapshot,
            "phase_started_at": previous.get("phase_started_at", now.isoformat()) if same_phase else now.isoformat(),
            "updated_at": now.isoformat(),
        }
        task.updated_at = now
        product.stage_snapshot = {
            **(product.stage_snapshot or {}), **snapshot,
            "stage": "generate_images", "current_image_slot": task.slot,
            "completed_image_slots": completed, "total_image_slots": total,
            "progress": int(completed * 100 / max(1, total)),
            "updated_at": now.isoformat(),
        }
        db.commit()


def _image_task_cancelled(task_id: UUID) -> bool:
    with SessionLocal() as db:
        task = db.get(ImageGenerationTaskRecord, task_id)
        if task is None or task.status == "cancelled":
            return True
        product = db.get(ProductRecord, task.product_id)
        if product is None or product.status == ProductStatus.CANCELLED.value:
            return True
        batch = db.get(BatchRecord, product.batch_id)
        return _batch_cancelled(batch)


def _finish_image_generation_stage(db, product, step, tasks) -> bool:
    """Finalize the parent stage once every independently queued slot is terminal."""

    terminal = {"succeeded", "failed", "cancelled"}
    if any(task.status not in terminal for task in tasks):
        return False
    attempt = db.scalar(select(JobAttemptRecord).where(
        JobAttemptRecord.step_id == step.id,
        JobAttemptRecord.attempt == step.attempt,
    ).with_for_update())
    batch = db.get(BatchRecord, product.batch_id)
    if product.status == ProductStatus.CANCELLED.value or _batch_cancelled(batch):
        _cancel_product_record(product)
        _finish_cancelled_stage(db, step, attempt)
        return False
    failed = [task for task in tasks if task.status != "succeeded"]
    now = _utc_now()
    if failed:
        message = next((task.error_message for task in failed if task.error_message), "图片槽位生成失败")
        error_code = next((
            str((task.result or {}).get("error_code"))
            for task in failed if (task.result or {}).get("error_code")
        ), "IMAGE_GENERATION_REQUEST_FAILED")
        step.status = "failed"
        step.finished_at = now
        step.duration_seconds = (now - step.started_at).total_seconds() if step.started_at else None
        step.error_code = error_code
        step.error_message = message[:1000]
        if attempt is not None:
            attempt.status = "failed"
            attempt.error = {"type": step.error_code, "message": step.error_message}
            attempt.lease_expires_at = None
        product.status = ProductStatus.FAILED.value
        draft = ProductDraft.model_validate(product.draft)
        draft.status = ProductStatus.FAILED
        draft.last_error = step.error_message
        product.draft = draft.model_dump(mode="json")
        manual_review = all(
            (task.result or {}).get("error_code") in {
                "IMAGE_SUBJECT_REVIEW_UNAVAILABLE", "IMAGE_SUBJECT_VALIDATION_UNCERTAIN",
            } for task in failed
        )
        product.stage_snapshot = {
            **(product.stage_snapshot or {}),
            "state": "awaiting_manual_subject_review" if manual_review else "failed",
            "last_error": step.error_message, "updated_at": now.isoformat(),
        }
        db.flush()
        finalize_batch_if_terminal(db, product.batch_id)
        return False

    ordered = sorted(tasks, key=lambda item: item.position)
    images = [dict(task.result or {}) for task in ordered]
    from app.generation.profiles import image_profile

    draft = ProductDraft.model_validate(product.draft)
    language = ImageTextLanguage(batch.image_text_language if batch else "en")
    profile = image_profile(batch.template_key if batch else "amazon-us-v1", language)
    data = {
        "images": images, "success_count": len(images), "expected_count": profile.expected_count,
        "image_strategy": profile.version, "slots": [item.slot for item in profile.slots],
    }
    output_dir = get_settings().storage_root / "batches" / str(product.batch_id) / "pipeline" / "products" / str(product.id)
    save_json(output_dir / "image_results.json", images)
    save_json(output_dir / "manifests" / "generate_images.json", {
        "step": "generate_images", "status": "succeeded", "idempotency_key": step.idempotency_key,
        "data": data, "issues": [], "reused": False,
    })
    _apply_stage_data(db, product, "generate_images", data)
    step.status = "succeeded"
    step.finished_at = now
    step.duration_seconds = (now - step.started_at).total_seconds() if step.started_at else None
    step.error_code = None
    step.error_message = None
    if attempt is not None:
        attempt.status = "succeeded"
        attempt.error = None
        attempt.lease_expires_at = None
    product.status = ProductStatus.QUEUED.value
    draft = ProductDraft.model_validate(product.draft)
    draft.status = ProductStatus.QUEUED
    draft.last_error = None
    product.draft = draft.model_dump(mode="json")
    product.dispatch_token = None
    product.dispatch_expires_at = None
    product.stage_snapshot = {
        **(product.stage_snapshot or {}), "state": "completed", "progress": 100,
        "current_image_slot": None, "completed_image_slots": len(images),
        "total_image_slots": len(images), "updated_at": now.isoformat(),
    }
    return True


def _detail_subject_tasks(tasks) -> list[ImageGenerationTaskRecord]:
    from app.vision.generated_subject import DETAIL_SUBJECT_SLOTS

    return [task for task in tasks if task.slot in DETAIL_SUBJECT_SLOTS]


def approve_product_generated_subjects(
    db, product: ProductRecord, step: PipelineStepRecord,
    tasks: list[ImageGenerationTaskRecord], reviewer: str,
) -> bool:
    """Record a human subject decision and resume the existing image stage."""

    detail_tasks = _detail_subject_tasks(tasks)
    if not detail_tasks:
        raise ValueError("商品没有可人工复核的详情图任务")
    allowed_codes = {
        "IMAGE_SUBJECT_VALIDATION_UNCERTAIN", "IMAGE_SUBJECT_REVIEW_UNAVAILABLE",
    }
    review_tasks = []
    for task in detail_tasks:
        result = dict(task.result or {})
        error_code = str(result.get("error_code") or "")
        if error_code == "IMAGE_SUBJECT_VALIDATION_FAILED":
            raise ValueError("模型已明确判定主体不一致，请重新生成图片后再继续")
        if error_code in allowed_codes:
            review_tasks.append(task)
        elif task.status != "succeeded":
            raise ValueError(f"图片槽位 {task.slot} 不是可人工放行的主体复核状态")
    if not review_tasks:
        raise ValueError("商品没有待人工确认的主体复核结果")
    now = _utc_now()
    for task in review_tasks:
        result = dict(task.result or {})
        automated = dict(result.get("subject_review") or {})
        result.pop("error_code", None)
        result["subject_review"] = {
            **automated,
            "decision": "pass", "passed": True,
            "reason": "人工确认生成图片与商品主体一致",
            "manual_override": True, "manual_reviewer": reviewer,
            "manual_reviewed_at": now.isoformat(),
            "automated_decision": automated.get("decision"),
            "automated_reason": automated.get("reason"),
            "automated_confidence": automated.get("confidence"),
        }
        task.result = result
        task.status = "succeeded"
        task.error_message = None
        task.manual_retry = False
        task.dispatch_token = None
        task.progress = {
            **(task.progress or {}), "state": "subject_review_manually_approved",
            "updated_at": now.isoformat(),
        }
    product.stage_snapshot = {
        **(product.stage_snapshot or {}),
        "state": "subject_review_manually_approved",
        "subject_review_token": None,
        "subject_review_started_at": None,
        "subject_review_retry_at": None,
        "manual_subject_reviewer": reviewer,
        "manual_subject_reviewed_at": now.isoformat(),
        "updated_at": now.isoformat(),
    }
    return _finish_image_generation_stage(db, product, step, tasks)


def _snapshot_datetime(value: object) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)


def _subject_review_dispatch_ready(snapshot: dict, now: datetime) -> bool:
    """Allow one fresh review claim, or recover a lost/expired claim."""

    if not snapshot.get("subject_review_token"):
        return False
    state = snapshot.get("state")
    if state == "awaiting_subject_review":
        return True
    if state == "subject_review_retry_wait":
        retry_at = _snapshot_datetime(snapshot.get("subject_review_retry_at"))
        return retry_at is None or retry_at <= now
    if state == "subject_reviewing":
        started_at = _snapshot_datetime(snapshot.get("subject_review_started_at"))
        return started_at is None or started_at <= now - timedelta(minutes=35)
    return False


def _queue_product_subject_review(db, product, step, tasks) -> tuple[str, str] | None:
    """Persist one product-level review claim after all four detail images exist."""

    detail_tasks = _detail_subject_tasks(tasks)
    if not detail_tasks or any(task.status not in {"succeeded", "review_pending"} for task in detail_tasks):
        return None
    if all(
        ((task.result or {}).get("subject_review") or {}).get("decision") == "pass"
        for task in detail_tasks
    ):
        return None
    token = uuid4().hex
    now = _utc_now().isoformat()
    for task in detail_tasks:
        task.progress = {
            **(task.progress or {}), "state": "awaiting_subject_review",
            "updated_at": now,
        }
    review_round = max(
        [int(((task.result or {}).get("subject_review") or {}).get("review_round") or 0) for task in detail_tasks],
        default=0,
    ) + 1
    product.stage_snapshot = {
        **(product.stage_snapshot or {}), "stage": "generate_images",
        "state": "awaiting_subject_review", "subject_review_token": token,
        "subject_review_round": review_round, "updated_at": now,
        "subject_review_started_at": None, "subject_review_retry_at": None,
    }
    return str(step.id), token


@dramatiq.actor(queue_name="image-generation", max_retries=0, time_limit=30 * 60 * 1000)
def review_product_generated_subjects(step_id: str, dispatch_token: str) -> None:
    """Review all four detail images once, then queue only clear failures for regeneration."""

    step_uuid = UUID(step_id)
    retry_review: tuple[str, str, int] | None = None
    image_retries: list[tuple[str, str]] = []
    resume_product_id: UUID | None = None
    with SessionLocal() as db:
        batch, product, step, tasks = _lock_image_review_records(db, step_uuid)
        if product is None or step is None or batch is None:
            return
        if product.status == ProductStatus.CANCELLED.value or _batch_cancelled(batch):
            return
        snapshot = dict(product.stage_snapshot or {})
        if snapshot.get("subject_review_token") != dispatch_token:
            return
        if not _subject_review_dispatch_ready(snapshot, _utc_now()):
            return
        detail_tasks = _detail_subject_tasks(tasks)
        if any(task.status not in {"succeeded", "review_pending"} for task in detail_tasks):
            return
        for task in detail_tasks:
            if task.status == "review_pending":
                task.status = "succeeded"
        now = _utc_now().isoformat()
        review_round = int(snapshot.get("subject_review_round") or 1)
        for task in detail_tasks:
            task.progress = {
                **(task.progress or {}), "state": "subject_reviewing",
                "review_round": review_round, "updated_at": now,
            }
        product.stage_snapshot = {
            **snapshot, "state": "subject_reviewing", "subject_review_started_at": now,
            "subject_review_retry_at": None, "updated_at": now,
        }
        draft = ProductDraft.model_validate(product.draft)
        output_dir = get_settings().storage_root / "batches" / str(product.batch_id) / "pipeline" / "products" / str(product.id)
        context = context_from_product(
            draft, output_dir, config_version=step.config_version,
            product_source=getattr(batch, "product_source", "amazon"),
            image_text_language=batch.image_text_language, template_key=batch.template_key,
        )
        generated = {task.slot: Path(str((task.result or {}).get("output") or "")) for task in detail_tasks}
        input_audit_path = output_dir / "image_input_audit.json"
        try:
            input_audit = json.loads(input_audit_path.read_text(encoding="utf-8")) if input_audit_path.is_file() else {}
        except (OSError, json.JSONDecodeError, TypeError):
            input_audit = {}
        reference_images = [Path(value) for value in input_audit.get("references", [])]
        db.commit()
        try:
            from app.vision.generated_subject import review_generated_product_subjects

            audit_path = output_dir / "audits" / f"product-subject-review.{review_round}.json"
            with diagnostic_context(
                trace_path=output_dir / "audits" / "subject-review-diagnostics.jsonl",
                batch_id=str(product.batch_id), product_id=str(product.id),
                review_round=review_round,
                service_attempt=int(snapshot.get("subject_review_transient_retries") or 0) + 1,
            ), diagnostic_phase(logger, "product_subject_review"):
                try:
                    audit = review_generated_product_subjects(
                        original_image=context.seed_images[0] if context.seed_images else Path(""),
                        generated_images=generated, reference_images=reference_images,
                        config=load_dotenv(Path(__file__).resolve().parents[2] / ".env"),
                        destination=audit_path,
                        action_reference_images=context.action_reference_images,
                        action_reference_facts=context.action_reference_facts,
                    )
                finally:
                    if audit_path.is_file():
                        attempt_audit = json.loads(audit_path.read_text(encoding="utf-8"))
                        attempt_audit.update(
                            review_round=review_round,
                            service_attempt=int(snapshot.get("subject_review_transient_retries") or 0) + 1,
                        )
                        save_json(audit_path.with_name(
                            f"{audit_path.stem}.service-{attempt_audit['service_attempt']}.json",
                        ), attempt_audit)
            audit["review_round"] = review_round
            audit["subject_retry_counts"] = {
                task.slot: int((task.progress or {}).get("subject_retry_count") or 0)
                for task in detail_tasks
            }
            save_json(audit_path, audit)
        except (VisionRateLimited, VisionTransientFailure) as error:
            batch, product, step, tasks = _lock_image_review_records(db, step_uuid)
            if product is None or step is None:
                return
            if product.status == ProductStatus.CANCELLED.value or _batch_cancelled(batch):
                return
            if (product.stage_snapshot or {}).get("subject_review_token") != dispatch_token:
                return
            count = int((product.stage_snapshot or {}).get("subject_review_transient_retries") or 0) + 1
            if count <= get_settings().max_vision_transient_retries:
                delay = max(1, int(error.retry_after))
                retry_at = _utc_now() + timedelta(seconds=delay)
                product.stage_snapshot = {
                    **(product.stage_snapshot or {}), "state": "subject_review_retry_wait",
                    "subject_review_transient_retries": count,
                    "retry_after_seconds": delay, "subject_review_started_at": None,
                    "subject_review_retry_at": retry_at.isoformat(), "updated_at": _utc_now().isoformat(),
                }
                for task in _detail_subject_tasks(tasks):
                    task.progress = {
                        **(task.progress or {}), "state": "subject_review_retry_wait",
                        "retry_after_seconds": delay, "updated_at": _utc_now().isoformat(),
                    }
                retry_review = (str(step.id), dispatch_token, delay * 1000)
            else:
                for task in _detail_subject_tasks(tasks):
                    task.status = "failed"
                    task.error_message = "商品主体复核服务不可用，已保留生成图片，请人工确认主体后继续上传"
                    task.result = {
                        **(task.result or {}),
                        "error_code": "IMAGE_SUBJECT_REVIEW_UNAVAILABLE",
                        "subject_review": {
                            **((task.result or {}).get("subject_review") or {}),
                            "available": False, "decision": "unavailable", "passed": False,
                            "reason": task.error_message, "service_error": str(error)[:500],
                            "audit_file": str(audit_path),
                        },
                    }
                    task.progress = {
                        **(task.progress or {}), "state": "subject_review_unavailable",
                        "updated_at": _utc_now().isoformat(),
                    }
                product.stage_snapshot = {
                    **(product.stage_snapshot or {}), "subject_review_token": None,
                    "subject_review_started_at": None, "subject_review_retry_at": None,
                }
                _finish_image_generation_stage(db, product, step, tasks)
            db.commit()
        else:
            batch, product, step, tasks = _lock_image_review_records(db, step_uuid)
            if product is None or step is None:
                return
            if product.status == ProductStatus.CANCELLED.value or _batch_cancelled(batch):
                return
            if (product.stage_snapshot or {}).get("subject_review_token") != dispatch_token:
                return
            decisions = audit.get("slots") or {}
            clear_failures: list[ImageGenerationTaskRecord] = []
            uncertain: list[ImageGenerationTaskRecord] = []
            for task in _detail_subject_tasks(tasks):
                decision = dict(decisions.get(task.slot) or {})
                decision["review_round"] = review_round
                task.result = {**(task.result or {}), "subject_review": decision}
                if decision.get("decision") == "fail":
                    clear_failures.append(task)
                elif decision.get("decision") != "pass":
                    uncertain.append(task)
                else:
                    task.progress = {
                        **(task.progress or {}), "state": "subject_review_passed",
                        "review_round": review_round, "updated_at": _utc_now().isoformat(),
                    }
            for task in clear_failures:
                retry_count = int((task.progress or {}).get("subject_retry_count") or 0)
                if retry_count < 1:
                    task.status = "queued"
                    task.manual_retry = False
                    task.dispatch_token = uuid4().hex
                    task.error_message = None
                    task.progress = {
                        "state": "subject_retry_queued", "subject_retry_strategy": True,
                        "subject_retry_count": retry_count + 1,
                        "review_reason": ((task.result or {}).get("subject_review") or {}).get("reason"),
                        "updated_at": _utc_now().isoformat(),
                    }
                    image_retries.append((str(task.id), task.dispatch_token))
                else:
                    task.status = "failed"
                    task.error_message = "换策略重生后主体复核仍明确失败"
                    task.result = {
                        **(task.result or {}), "error_code": "IMAGE_SUBJECT_VALIDATION_FAILED",
                    }
                    task.progress = {
                        **(task.progress or {}), "state": "subject_review_failed",
                        "updated_at": _utc_now().isoformat(),
                    }
            for task in uncertain:
                if image_retries:
                    task.status = "review_pending"
                    task.error_message = None
                    task.progress = {
                        **(task.progress or {}), "state": "awaiting_subject_review",
                        "review_reason": ((task.result or {}).get("subject_review") or {}).get("reason"),
                        "updated_at": _utc_now().isoformat(),
                    }
                else:
                    task.status = "failed"
                    task.error_message = "商品主体复核结果不确定，保留本地预览并停止自动上传"
                    task.result = {
                        **(task.result or {}), "error_code": "IMAGE_SUBJECT_VALIDATION_UNCERTAIN",
                    }
                    task.progress = {
                        **(task.progress or {}), "state": "subject_review_uncertain",
                        "updated_at": _utc_now().isoformat(),
                    }
            product.stage_snapshot = {
                **(product.stage_snapshot or {}), "subject_review_token": None,
                "subject_review_transient_retries": 0, "subject_review_started_at": None,
                "subject_review_retry_at": None,
                "state": "subject_retry_queued" if image_retries else (product.stage_snapshot or {}).get("state"),
                "current_image_slot": (
                    next((task.slot for task in clear_failures if task.status == "queued"), None)
                    if image_retries else (product.stage_snapshot or {}).get("current_image_slot")
                ),
                "updated_at": _utc_now().isoformat(),
            }
            if not image_retries:
                if _finish_image_generation_stage(db, product, step, tasks):
                    resume_product_id = product.id
            db.commit()
    if retry_review is not None:
        review_product_generated_subjects.send_with_options(
            args=(retry_review[0], retry_review[1]), delay=retry_review[2],
        )
    for task_id, token in image_retries:
        run_image_generation_slot.send(task_id, token)
    if resume_product_id is not None:
        dispatch_queued_product(resume_product_id)


@dramatiq.actor(queue_name="image-generation", max_retries=0, time_limit=20 * 60 * 1000)
def run_image_generation_slot(task_id: str, dispatch_token: str) -> None:
    """Generate one image slot and let the last terminal slot resume its product pipeline."""

    identifier = UUID(task_id)
    resume_product_id: UUID | None = None
    retry: tuple[str, int] | None = None
    subject_review_dispatch: tuple[str, str] | None = None
    with SessionLocal() as db, ExitStack() as generation_locks:
        batch, product, step, task = _lock_image_task_records(db, identifier)
        if task is None or task.status != "queued" or task.dispatch_token != dispatch_token:
            return
        if (
            product is None or step is None or product.status == ProductStatus.CANCELLED.value
            or _batch_cancelled(batch)
        ):
            task.status = "cancelled"
            task.dispatch_token = None
            task.manual_retry = False
            task.error_message = "批次已取消"
            task.progress = {
                **(task.progress or {}), "state": "cancelled",
                "message": "批次已取消", "updated_at": _utc_now().isoformat(),
            }
            if product is not None and _batch_cancelled(batch):
                _cancel_product_record(product)
            db.commit()
            return
        task.status = "waiting_slot"
        task.attempt += 1
        manual_retry = bool(task.manual_retry)
        resume_pipeline_after_retry = bool((task.progress or {}).get("resume_pipeline_after_retry"))
        subject_retry_strategy = bool((task.progress or {}).get("subject_retry_strategy"))
        previous_review = (task.result or {}).get("subject_review") or {}
        subject_review_reason = str(
            (task.progress or {}).get("review_reason")
            or (previous_review.get("reason") if previous_review.get("decision") == "fail" else "") or ""
        )
        subject_retry_count = int((task.progress or {}).get("subject_retry_count") or 0)
        vision_transient_retries = int((task.progress or {}).get("vision_transient_retries", 0))
        task.progress = {
            "state": "waiting_product_slot", "vision_transient_retries": vision_transient_retries,
            **({"resume_pipeline_after_retry": True} if resume_pipeline_after_retry else {}),
            **({"subject_retry_strategy": True, "subject_retry_count": subject_retry_count}
               if subject_retry_strategy else {}),
            **({"review_reason": subject_review_reason} if subject_review_reason else {}),
            "updated_at": _utc_now().isoformat(),
        }
        product.stage_snapshot = {
            **(product.stage_snapshot or {}), "stage": "generate_images", "state": "starting",
            "current_image_slot": task.slot, "updated_at": _utc_now().isoformat(),
        }
        db.commit()
        try:
            from app.generation.rate_limit import product_image_generation_lock

            # Keep the product lock through OSS publication so queued template retries see the new plain image.
            generation_locks.enter_context(product_image_generation_lock(
                str(product.id), cancel_check=lambda: _image_task_cancelled(identifier),
            ))
            batch, product, step, task = _lock_image_task_records(db, identifier)
            if (
                task is None or product is None or step is None or task.status == "cancelled"
                or product.status == ProductStatus.CANCELLED.value or _batch_cancelled(batch)
            ):
                return
            draft = ProductDraft.model_validate(product.draft)
            context = context_from_product(
                draft,
                get_settings().storage_root / "batches" / str(product.batch_id) / "pipeline" / "products" / str(product.id),
                config_version=step.config_version,
                product_source=getattr(batch, "product_source", "amazon") if batch else "amazon",
                image_text_language=batch.image_text_language if batch else "en",
                template_key=batch.template_key if batch else "amazon-us-v1",
                progress_callback=lambda snapshot: _image_task_progress(identifier, snapshot),
                cancel_check=lambda: _image_task_cancelled(identifier),
                requested_image_slot=task.slot,
                force_image_generation=manual_retry,
                subject_retry_strategy=subject_retry_strategy,
                subject_review_reason=subject_review_reason,
                image_task_attempt=task.attempt,
            )
            task.status = "running"
            task.progress = {
                "state": "preparing_inputs" if task.slot in {
                    "00_product_main_plain", "00_product_main_text",
                } else "preparing_references",
                "vision_transient_retries": vision_transient_retries,
                **({"resume_pipeline_after_retry": True} if resume_pipeline_after_retry else {}),
                **({"subject_retry_strategy": True, "subject_retry_count": subject_retry_count}
                   if subject_retry_strategy else {}),
                **({"review_reason": subject_review_reason} if subject_review_reason else {}),
                "updated_at": _utc_now().isoformat(),
            }
            db.commit()
            result = generate_images(context)
        except ImageGenerationCancelled:
            batch, product, step, task = _lock_image_task_records(db, identifier)
            if task is None:
                return
            task.status = "cancelled"
            task.dispatch_token = None
            task.manual_retry = False
            task.error_message = "批次已取消" if _batch_cancelled(batch) else "图片任务已取消"
            task.progress = {
                **(task.progress or {}), "state": "cancelled",
                "message": task.error_message, "updated_at": _utc_now().isoformat(),
            }
            if _batch_cancelled(batch):
                _cancel_product_record(product)
                _finish_cancelled_stage(db, step, db.scalar(select(JobAttemptRecord).where(
                    JobAttemptRecord.step_id == step.id,
                    JobAttemptRecord.attempt == step.attempt,
                ).with_for_update()) if step is not None else None)
        except VisionRateLimited as error:
            batch, product, step, task = _lock_image_task_records(db, identifier)
            if task is None or product is None or step is None:
                return
            if (
                task.status != "cancelled" and not _batch_cancelled(batch)
                and task.attempt < get_settings().max_rate_limit_retries
            ):
                task.status = "queued"
                task.dispatch_token = uuid4().hex
                task.error_message = str(error)[:1000]
                retry = (task.dispatch_token, max(1, int(error.retry_after)) * 1000)
                task.progress = {
                    "state": "rate_limit_wait", "retry_after_seconds": max(1, int(error.retry_after)),
                    **_preserved_image_progress(task.progress),
                    "updated_at": _utc_now().isoformat(),
                }
            elif task.status != "cancelled" and not _batch_cancelled(batch):
                task.status = "failed"
                task.error_message = "图片服务持续不可用，槽位重试次数已耗尽"
        except VisionTransientFailure as error:
            batch, product, step, task = _lock_image_task_records(db, identifier)
            if task is None or product is None or step is None:
                return
            retry_count = int((task.progress or {}).get("vision_transient_retries", 0)) + 1
            if (
                task.status != "cancelled" and not _batch_cancelled(batch)
                and retry_count <= get_settings().max_vision_transient_retries
            ):
                task.status = "queued"
                task.dispatch_token = uuid4().hex
                task.error_message = str(error)[:1000]
                delay_seconds = max(1, int(error.retry_after))
                retry = (task.dispatch_token, delay_seconds * 1000)
                task.progress = {
                    "state": "vision_retry_wait",
                    **_preserved_image_progress(task.progress),
                    "vision_transient_retries": retry_count,
                    "retry_after_seconds": delay_seconds,
                    "message": str(error)[:500],
                    "updated_at": _utc_now().isoformat(),
                }
            elif task.status != "cancelled" and not _batch_cancelled(batch):
                task.status = "failed"
                task.error_message = "Top1 视觉复核服务连接持续失败，槽位延迟重试次数已耗尽"
                task.progress = {
                    "state": "failed", "vision_transient_retries": retry_count,
                    "message": task.error_message, "updated_at": _utc_now().isoformat(),
                }
        except ExternalReferenceUnavailable as error:
            batch, product, step, task = _lock_image_task_records(db, identifier)
            if task is None or product is None or step is None:
                return
            if task.status != "cancelled" and not _batch_cancelled(batch):
                task.status = "failed"
                task.error_message = str(error)[:1000]
                task.result = {**(task.result or {}), "error_code": error.code}
        except Exception as error:
            batch, product, step, task = _lock_image_task_records(db, identifier)
            if task is None or product is None or step is None:
                return
            if task.status != "cancelled" and not _batch_cancelled(batch):
                task.status = "failed"
                task.error_message = str(error)[:1000]
            elif _batch_cancelled(batch):
                task.status = "cancelled"
                task.dispatch_token = None
                task.manual_retry = False
                task.error_message = "批次已取消"
                _cancel_product_record(product)
        else:
            batch, product, step, task = _lock_image_task_records(db, identifier)
            if task is None or product is None or step is None:
                return
            if (
                task.status == "cancelled" or product.status == ProductStatus.CANCELLED.value
                or _batch_cancelled(batch)
            ):
                task.status = "cancelled"
                task.dispatch_token = None
                task.manual_retry = False
                task.error_message = "批次已取消" if _batch_cancelled(batch) else "图片任务已取消"
                if _batch_cancelled(batch):
                    _cancel_product_record(product)
            elif result.status == StepStatus.SUCCEEDED and result.data.get("images"):
                task.result = dict(result.data["images"][0])
                if task.slot not in {"00_product_main_plain", "00_product_main_text"}:
                    snapshot = dict(product.stage_snapshot or {})
                    snapshot.pop("last_reference_retry_scope", None)
                    product.stage_snapshot = snapshot
                if subject_retry_strategy:
                    task.result["subject_retry_count"] = subject_retry_count
                task.error_message = None
                try:
                    if manual_retry and not resume_pipeline_after_retry:
                        from app.assets.oss import OssAssetStore
                        from app.config import load_dotenv, oss_is_configured

                        task.progress = {
                            "state": "uploading_retry", "phase_started_at": _utc_now().isoformat(),
                            "updated_at": _utc_now().isoformat(),
                        }
                        output = Path(str(task.result["output"]))
                        product_id = str(product.id)
                        slot = task.slot
                        # Publish the upload phase before performing network I/O.
                        db.commit()
                        config = load_dotenv(Path(__file__).resolve().parents[2] / ".env")
                        if not oss_is_configured(config):
                            raise RuntimeError("图片已生成，但 OSS 未配置，无法完成单图重试上传")
                        uploaded = OssAssetStore(config).upload(
                            output, product_id=product_id, role=slot,
                        )
                        batch, product, step, task = _lock_image_task_records(db, identifier)
                        if task is None or product is None or step is None:
                            return
                        if (
                            task.status == "cancelled" or product.status == ProductStatus.CANCELLED.value
                            or _batch_cancelled(batch)
                        ):
                            return
                        task.result = {
                            **task.result,
                            "oss": {
                                "ok": bool(uploaded.get("ok")),
                                "public_url": uploaded.get("public_url"),
                                "public_reachable": bool(uploaded.get("public_reachable")),
                                "public_status": uploaded.get("public_status"),
                                "public_error": uploaded.get("public_error"),
                                "object_key": uploaded.get("object_key"),
                                "sha256": uploaded.get("sha256"),
                            },
                        }
                        if not uploaded.get("ok") or not uploaded.get("public_reachable"):
                            raise RuntimeError(
                                f"图片已生成并上传，但公网访问校验失败：{uploaded.get('public_error') or '未知错误'}"
                            )
                        # Only replace the visible asset after the new OSS object is confirmed.
                        # A failed manual retry therefore leaves the previous good image intact.
                        _apply_stage_data(db, product, "generate_images", {"images": [task.result]})
                        asset = db.scalar(select(AssetRecord).where(
                            AssetRecord.product_id == product.id,
                            AssetRecord.slot == task.slot,
                            AssetRecord.origin == "generated",
                        ))
                        if asset is None:
                            raise RuntimeError("图片已生成并上传，但找不到对应资产记录")
                        asset.public_url = uploaded.get("public_url")
                        asset.public_verified = True
                    else:
                        _apply_stage_data(db, product, "generate_images", {"images": [task.result]})
                    task.status = "succeeded"
                except Exception as error:
                    batch, product, step, task = _lock_image_task_records(db, identifier)
                    if task is None or product is None or step is None or task.status == "cancelled":
                        return
                    task.status = "failed"
                    task.error_message = str(error)[:1000]
            else:
                task.status = "failed"
                if result.data.get("images"):
                    task.result = dict(result.data["images"][0])
                task.error_message = "; ".join(issue.message for issue in result.issues)[:1000] or "图片槽位生成失败"
        if task.status in {"succeeded", "failed", "cancelled"}:
            task.progress = {
                **(task.progress or {}), "state": task.status,
                "updated_at": _utc_now().isoformat(),
            }
        if manual_retry and task.status != "queued":
            task.manual_retry = False
        if task.status == "failed" and (not manual_retry or resume_pipeline_after_retry):
            subject_validation_terminal = str((task.result or {}).get("error_code") or "").startswith(
                "IMAGE_SUBJECT_"
            )
            siblings = db.scalars(select(ImageGenerationTaskRecord).where(
                ImageGenerationTaskRecord.step_id == task.step_id,
                ImageGenerationTaskRecord.position > task.position,
                ImageGenerationTaskRecord.status.in_(("blocked", "queued", "waiting_slot", "review_pending")),
            ).with_for_update()).all()
            if not subject_validation_terminal:
                for sibling in siblings:
                    sibling.status = "cancelled"
                    sibling.error_message = "同商品其他图片槽位失败，已停止后续生成"
        tasks = db.scalars(select(ImageGenerationTaskRecord).where(
            ImageGenerationTaskRecord.step_id == task.step_id,
        ).order_by(ImageGenerationTaskRecord.position).with_for_update()).all()
        continue_stage = (not manual_retry) or resume_pipeline_after_retry
        if task.status == "succeeded" and continue_stage:
            next_task = next((
                item for item in tasks
                if item.position > task.position and item.status == "blocked"
            ), None)
            if next_task is not None:
                next_task.status = "queued"
                next_task.dispatch_token = uuid4().hex
                retry = (next_task.dispatch_token, 0)
                task_id = str(next_task.id)
        if subject_retry_strategy and task.status == "succeeded":
            for sibling in tasks:
                if sibling.status == "review_pending":
                    sibling.status = "succeeded"
        if continue_stage and retry is None:
            subject_review_dispatch = _queue_product_subject_review(db, product, step, tasks)
            if subject_review_dispatch is None and _finish_image_generation_stage(db, product, step, tasks):
                resume_product_id = product.id
        db.commit()
    if retry is not None:
        token, delay = retry
        if delay:
            run_image_generation_slot.send_with_options(args=(task_id, token), delay=delay)
        else:
            run_image_generation_slot.send(task_id, token)
    elif subject_review_dispatch is not None:
        review_product_generated_subjects.send(*subject_review_dispatch)
    elif resume_product_id is not None:
        dispatch_queued_product(resume_product_id)


def _fail_interrupted_product_imports(db) -> None:
    """A processing record without its session advisory lock has lost its worker."""
    if not db.bind or db.bind.dialect.name != "postgresql":
        return
    records = db.scalars(select(ImportRecord).where(
        ImportRecord.kind == "product_processing", ImportRecord.status == "parsing",
    )).all()
    for record in records:
        digest = (record.summary or {}).get("content_sha256")
        if not digest:
            continue
        lock_key = _import_lock_key(record.batch_id, record.kind, digest)
        if not db.scalar(text("SELECT pg_try_advisory_xact_lock(:key)"), {"key": lock_key}):
            continue
        db.refresh(record, with_for_update=True)
        if record.status != "parsing":
            continue
        record.status = "failed"
        record.error_code = "PRODUCT_PROCESSING_INTERRUPTED"
        record.error_message = "后台进程已中断；已识别字段和编号已保存，可点击重试继续生成白底主图"
        record.next_retry_at = None


def _claim_recovery_tick(now: datetime | None = None) -> bool:
    """每个 15 秒时间桶只允许一个恢复扫描，并让旧的重复调度链自然终止。"""

    bucket = int((now or _utc_now()).timestamp()) // 15
    try:
        from redis import Redis

        client = Redis.from_url(
            get_settings().redis_url, socket_connect_timeout=0.4, socket_timeout=0.4,
            decode_responses=True,
        )
        try:
            return bool(client.set(f"crawler:recover-stale-jobs:{bucket}", "1", nx=True, ex=60))
        finally:
            client.close()
    except Exception:
        # Redis 不可用时 broker 同样无法继续投递；仍允许本轮数据库恢复执行。
        return True


@dramatiq.actor(queue_name="maintenance", max_retries=2, min_backoff=5000)
def recover_stale_jobs() -> bool:
    """依据 PostgreSQL 恢复 Redis 丢失的导入、排队任务和过期租约。"""

    if not _claim_recovery_tick():
        return False
    now = _utc_now()
    product_ids: set[UUID] = set()
    import_ids: set[UUID] = set()
    single_job_ids: set[UUID] = set()
    image_task_dispatches: set[tuple[UUID, str]] = set()
    subject_review_dispatches: set[tuple[UUID, str]] = set()
    with SessionLocal() as db:
        cancelled_batch_tasks = db.scalars(
            select(ImageGenerationTaskRecord)
            .join(ProductRecord, ProductRecord.id == ImageGenerationTaskRecord.product_id)
            .join(BatchRecord, BatchRecord.id == ProductRecord.batch_id)
            .where(
                BatchRecord.cancel_requested_at.is_not(None),
                ImageGenerationTaskRecord.status.in_(("blocked", "queued", "waiting_slot", "running", "review_pending")),
            )
        ).all()
        for task in cancelled_batch_tasks:
            task.status = "cancelled"
            task.dispatch_token = None
            task.manual_retry = False
            task.error_message = "批次已取消"
            task.progress = {
                **(task.progress or {}), "state": "cancelled",
                "message": "批次已取消", "updated_at": now.isoformat(),
            }
        queued_image_tasks = db.scalars(select(ImageGenerationTaskRecord).where(
            ImageGenerationTaskRecord.status == "queued",
        ).join(ProductRecord, ProductRecord.id == ImageGenerationTaskRecord.product_id)
          .join(BatchRecord, BatchRecord.id == ProductRecord.batch_id)
          .where(
              BatchRecord.cancel_requested_at.is_(None),
              ProductRecord.status != ProductStatus.CANCELLED.value,
          )).all()
        stale_image_tasks = db.scalars(select(ImageGenerationTaskRecord).where(
            ImageGenerationTaskRecord.status.in_(("running", "waiting_slot")),
            ImageGenerationTaskRecord.updated_at < now - timedelta(minutes=20),
        ).join(ProductRecord, ProductRecord.id == ImageGenerationTaskRecord.product_id)
          .join(BatchRecord, BatchRecord.id == ProductRecord.batch_id)
          .where(
              BatchRecord.cancel_requested_at.is_(None),
              ProductRecord.status != ProductStatus.CANCELLED.value,
          )).all()
        for task in stale_image_tasks:
            task.status = "queued"
            task.dispatch_token = uuid4().hex
            task.error_message = "图片 worker 心跳过期，槽位已自动重新入队"
        queued_image_tasks.extend(stale_image_tasks)
        for task in queued_image_tasks:
            task.dispatch_token = task.dispatch_token or uuid4().hex
            image_task_dispatches.add((task.id, task.dispatch_token))
        reviewing_products = db.scalars(
            select(ProductRecord)
            .join(BatchRecord, BatchRecord.id == ProductRecord.batch_id)
            .where(
                ProductRecord.status == ProductStatus.GENERATING_IMAGES.value,
                BatchRecord.cancel_requested_at.is_(None),
            )
        ).all()
        for product in reviewing_products:
            snapshot = dict(product.stage_snapshot or {})
            if not _subject_review_dispatch_ready(snapshot, now):
                continue
            step = db.scalar(select(PipelineStepRecord).where(
                PipelineStepRecord.product_id == product.id,
                PipelineStepRecord.name == "generate_images",
                PipelineStepRecord.status == "running",
            ).order_by(PipelineStepRecord.created_at.desc()).limit(1))
            if step is not None:
                subject_review_dispatches.add((step.id, str(snapshot["subject_review_token"])))
        queued_single_jobs = db.scalars(select(SingleImageJobRecord).where(
            SingleImageJobRecord.status == "queued",
        )).all()
        waiting_single_jobs = db.scalars(select(SingleImageJobRecord).where(
            SingleImageJobRecord.status == "waiting_rate_limit",
            (SingleImageJobRecord.next_retry_at.is_(None)) | (SingleImageJobRecord.next_retry_at <= now),
        )).all()
        for job in waiting_single_jobs:
            job.status = "queued"
            job.next_retry_at = None
        queued_single_jobs.extend(waiting_single_jobs)
        stale_single_jobs = db.scalars(select(SingleImageJobRecord).where(
            SingleImageJobRecord.status.in_({
                "recognizing", "collecting", "selecting_references", "generating", "uploading",
            }),
            SingleImageJobRecord.updated_at < now - timedelta(minutes=100),
        )).all()
        for job in stale_single_jobs:
            job.status = "queued"
            job.next_retry_at = None
            job.error_code = "WORKER_LEASE_EXPIRED"
            job.error_message = "worker 长时间无心跳，任务已自动重新入队"
            job.stage_snapshot = {
                **(job.stage_snapshot or {}),
                "stage": "queued_recovery",
                "recovered_at": now.isoformat(),
            }
        queued_single_jobs.extend(stale_single_jobs)
        single_job_ids.update(item.id for item in queued_single_jobs)
        pending_imports = db.scalars(select(ImportRecord).where(ImportRecord.status == "pending")).all()
        import_ids.update(item.id for item in pending_imports)
        waiting_imports = db.scalars(select(ImportRecord).where(
            ImportRecord.status == "waiting_rate_limit",
            (ImportRecord.next_retry_at.is_(None)) | (ImportRecord.next_retry_at <= now),
        )).all()
        for item in waiting_imports:
            item.status = "pending"
            item.next_retry_at = None
            import_ids.add(item.id)
        _fail_interrupted_product_imports(db)
        stale_imports = db.scalars(select(ImportRecord).where(
            ImportRecord.kind != "product_processing",
            ImportRecord.status == "parsing",
            ImportRecord.updated_at < now - timedelta(minutes=15),
        )).all()
        for item in stale_imports:
            item.status = "pending"
            item.error_code = "PARSING_LEASE_EXPIRED"
            item.error_message = "解析进程中断，任务已自动重新入队"
            import_ids.add(item.id)
        queued = db.scalars(
            select(ProductRecord)
            .join(BatchRecord, BatchRecord.id == ProductRecord.batch_id)
            .where(
                ProductRecord.status == ProductStatus.QUEUED.value,
                BatchRecord.cancel_requested_at.is_(None),
            )
        ).all()
        for product in queued:
            pending_steps = db.scalars(select(PipelineStepRecord).where(
                PipelineStepRecord.product_id == product.id,
                PipelineStepRecord.status == "pending",
            )).all()
            deferred = False
            for step in pending_steps:
                waiting = db.scalars(select(JobAttemptRecord).where(
                    JobAttemptRecord.step_id == step.id,
                    JobAttemptRecord.status == "waiting_rate_limit",
                    JobAttemptRecord.lease_expires_at.is_not(None),
                )).all()
                if any(item.lease_expires_at > now for item in waiting):
                    deferred = True
                    break
            if not deferred:
                product_ids.add(product.id)
        expired_attempts = db.scalars(select(JobAttemptRecord).where(
            JobAttemptRecord.status == "running",
            JobAttemptRecord.lease_expires_at.is_not(None),
            JobAttemptRecord.lease_expires_at < now,
        )).all()
        for attempt in expired_attempts:
            step = db.get(PipelineStepRecord, attempt.step_id)
            if not step:
                continue
            product = db.get(ProductRecord, step.product_id)
            if not product:
                continue
            product, locked_batch = _lock_pipeline_records(db, product.id, product.batch_id)
            if not product or product.status in {
                ProductStatus.CANCELLED.value, ProductStatus.COMPLETED.value,
                ProductStatus.COMPLETED_WITH_BLOCKERS.value, ProductStatus.FAILED.value,
            }:
                continue
            if _batch_cancelled(locked_batch):
                _cancel_product_record(product)
                _finish_cancelled_stage(db, step, attempt)
                continue
            db.refresh(attempt)
            if attempt.status != "running" or attempt.lease_expires_at is None or attempt.lease_expires_at >= now:
                continue
            attempt.status = "failed"
            attempt.lease_expires_at = None
            attempt.error = {"type": "LEASE_EXPIRED", "message": "worker 租约过期，任务已重新入队"}
            step.status = "failed"
            step.error_code = "LEASE_EXPIRED"
            step.error_message = "worker 租约过期，任务已重新入队"
            step.finished_at = now
            retry_allowed = _use_retry_budget(product, "pipeline", 3)
            product.status = ProductStatus.QUEUED.value if retry_allowed else ProductStatus.FAILED.value
            product.dispatch_token = None
            product.dispatch_expires_at = None
            draft = ProductDraft.model_validate(product.draft)
            draft.status = ProductStatus(product.status)
            draft.last_error = step.error_message
            product.draft = draft.model_dump(mode="json")
            if retry_allowed:
                product_ids.add(product.id)
            else:
                db.flush()
                finalize_batch_if_terminal(db, product.batch_id)
        db.commit()
    for import_id in import_ids:
        parse_import.send(str(import_id))
    for product_id in product_ids:
        dispatch_queued_product(product_id)
    for job_id in single_job_ids:
        run_single_image_job.send(str(job_id))
    for task_id, token in image_task_dispatches:
        run_image_generation_slot.send(str(task_id), token)
    for step_id, token in subject_review_dispatches:
        review_product_generated_subjects.send(str(step_id), token)
    return True


# 单图任务包含采集和六张图片生成，必须长于单次 HTTP 超时与图片级重试总和。
# 图片请求自身仍有明确超时；这里防止 Dramatiq 默认 10 分钟在半途中异步终止任务。
@dramatiq.actor(
    queue_name="single-image", max_retries=0, min_backoff=15000, max_backoff=60000,
    time_limit=90 * 60 * 1000,
)
def run_single_image_job(job_id: str) -> None:
    """执行可恢复单图任务；延迟重试由数据库 next_retry_at 扫描恢复。"""

    from app.single_image_generation.service import execute_single_image_job

    identifier = UUID(job_id)
    with diagnostic_context(
        trace_path=get_settings().storage_root / "single-image" / str(identifier) / "single-image-diagnostics.jsonl",
        single_image_job_id=str(identifier),
    ):
        execute_single_image_job(identifier)
