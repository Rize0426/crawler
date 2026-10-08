"""商品导入与流水线 actor。

消息只传数据库 ID。actor 每次从 PostgreSQL 读取最新快照，并通过数据库唯一约束
保证重复投递不会重复提交已成功阶段。
"""

from __future__ import annotations

import hashlib
import json
import mimetypes
import re
import socket
import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import UUID

import dramatiq
from sqlalchemy import delete, select, text

from app.db.models import (
    ArtifactRecord, AssetRecord, BatchRecord, ImportRecord, JobAttemptRecord,
    PipelineStepRecord, ProductRecord, SingleImageJobRecord, ValidationIssueRecord,
)
from app.db.session import SessionLocal
from PIL import Image

from app.domain.contracts import (
    AssetRole, FieldSource, ImageTextLanguage, InputAsset, ProductDraft,
    ProductStatus, SourceField, StepStatus,
)
from app.domain.state_machine import aggregate_batch_status
from app.export.batch_excel import VerifiedAssetUrls, export_batch
from app.config import load_dotenv
from app.importers import (
    apply_vision_form_data, complete_missing_fields, import_archive, import_json, import_loose_files,
    import_txt, merge_txt_context, translate_missing_listing_fields,
)
from app.importers.service import import_content_sha256
from app.importers.listing import parse_listing_text
from app.importers.vision import analyze_product_images
from app.paths import ROOT
from app.export.templates import get_platform_template
from app.pipeline.context import context_from_product
from app.pipeline.stages import collect_candidates, export_product, generate_copy, generate_images, rank_candidates, upload_assets
from app.settings import get_settings
from app.worker.broker import broker  # noqa: F401  导入即完成 broker 注册
from app.vision.contracts import ExternalReferenceUnavailable, VisionRateLimited


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _contains_cjk(value: object) -> bool:
    """判断视觉回填值是否仍为中文，避免未翻译内容进入英文 Listing 栏位。"""
    return bool(re.search(r"[\u3400-\u9fff]", str(value or "")))


def _filter_untranslated_vision_listing(form_data: object, draft: ProductDraft) -> dict:
    """保留事实类视觉字段；英文栏位候选若为中文则交给翻译链路处理。"""

    if not isinstance(form_data, dict):
        return {}
    filtered = dict(form_data)
    has_listing_source = any(
        draft.form_data.get(key) not in (None, "", [])
        for key in ("title_zh", "bullets_zh", "description_zh", "search_terms_zh")
    ) if isinstance(draft.form_data, dict) else False
    for key in ("product_name", "title", "description", "core_keyword"):
        if _contains_cjk(filtered.get(key)) or (has_listing_source and key in {"product_name", "title", "description"}):
            # 保留中文源的审计副本，翻译阶段会读取这些标准化键名。
            target_key = {
                "product_name": "title_zh", "title": "title_zh",
                "description": "description_zh", "core_keyword": "search_terms_zh",
            }[key]
            filtered.setdefault(target_key, filtered.get(key))
            filtered.pop(key, None)
    selling_points = filtered.get("selling_points")
    if isinstance(selling_points, list) and (any(_contains_cjk(item) for item in selling_points) or has_listing_source):
        filtered.setdefault("bullets_zh", selling_points)
        filtered.pop("selling_points", None)
    elif isinstance(selling_points, str) and (_contains_cjk(selling_points) or has_listing_source):
        filtered.setdefault("bullets_zh", selling_points)
        filtered.pop("selling_points", None)
    return filtered


def _preferred_listing_text_path(paths: list[Path]) -> Path | None:
    """优先把明确 Listing 文案 TXT 传给视觉服务，资产说明只作为合并参考。"""

    for path in paths:
        try:
            raw = path.read_bytes()
            text = ""
            for encoding in ("utf-8-sig", "gb18030"):
                try:
                    text = raw.decode(encoding)
                    break
                except UnicodeDecodeError:
                    continue
            if not text:
                continue
        except OSError:
            continue
        parsed = parse_listing_text(text, filename=path.name)
        if parsed.get("is_listing") and not parsed.get("is_asset_guide"):
            return path
    return paths[0] if paths else None


def _save_product(db, batch_id: UUID, draft: ProductDraft) -> ProductRecord:
    from app.api.service import sync_product_children

    draft.batch_id = batch_id
    record = ProductRecord(
        id=draft.id, batch_id=batch_id, version=draft.version, status=draft.status.value,
        spu=draft.spu.value, draft=draft.model_dump(mode="json"),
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


@dramatiq.actor(queue_name="imports", max_retries=2, min_backoff=5000)
def parse_import(import_id: str) -> None:
    """解析上传文件。校验失败只标记当前导入，不影响同批其他文件。"""

    with SessionLocal() as db:
        record = db.get(ImportRecord, UUID(import_id))
        if not record or record.status == "completed":
            return
        source = Path(record.storage_path)
        content_sha256 = import_content_sha256(source)
        if db.bind and db.bind.dialect.name == "postgresql":
            lock_key = int.from_bytes(bytes.fromhex(content_sha256[:16]), byteorder="big", signed=True)
            db.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": lock_key})
        earlier_records = db.scalars(select(ImportRecord).where(
            ImportRecord.batch_id == record.batch_id,
            ImportRecord.id != record.id,
            ImportRecord.created_at <= record.created_at,
            ImportRecord.status.in_({"pending", "parsing", "completed"}),
        )).all()
        duplicate = next((
            item for item in earlier_records
            if Path(item.storage_path).exists() and import_content_sha256(Path(item.storage_path)) == content_sha256
        ), None)
        summary = dict(record.summary or {})
        summary["content_sha256"] = content_sha256
        record.summary = summary
        if duplicate:
            record.status = "failed"
            record.error_code = "DUPLICATE_IMPORT"
            record.error_message = f"该文件与本批次中的 {duplicate.original_name} 内容相同，未重复生成商品"
            db.commit()
            return
        record.status = "parsing"
        db.commit()
        try:
            suffix = source.suffix.lower()
            vision_config = load_dotenv(ROOT / ".env")
            txt_path_for_vision: Path | None = None
            txt_content_for_vision: str | None = None
            if source.is_dir():
                loose_files = sorted(path for path in source.iterdir() if path.is_file())
                txt_candidates = [path for path in loose_files if path.suffix.lower() == ".txt"]
                txt_path_for_vision = _preferred_listing_text_path(txt_candidates)
                txt_content_for_vision = merge_txt_context(txt_candidates) if txt_candidates else None
                draft = import_loose_files(loose_files)
            elif suffix in {".zip", ".rar"}:
                extracted = source.parent / "extracted"
                if extracted.exists():
                    shutil.rmtree(extracted)
                draft = import_archive(source, extracted)
                txt_candidates = sorted(extracted.rglob("*.txt"))
                txt_path_for_vision = _preferred_listing_text_path(txt_candidates)
                txt_content_for_vision = merge_txt_context(txt_candidates) if txt_candidates else None
            elif suffix == ".txt":
                draft = import_txt(source)
                txt_path_for_vision = source
                txt_content_for_vision = merge_txt_context([source])
            elif suffix == ".json":
                draft = import_json(source)
            else:
                raise ValueError("IMPORT_TYPE_UNSUPPORTED")
            # 本地解析后只对仍缺失的事实字段做一次轻量定向补全。
            if txt_content_for_vision:
                draft, light_model_audit = complete_missing_fields(
                    draft, txt_content_for_vision, vision_config,
                    source_file=txt_path_for_vision.name if txt_path_for_vision else "light_model",
                )
            else:
                light_model_audit = {"called": False, "requested_fields": []}
            # 中文 Listing 源字段先翻译，后续视觉回填不得覆盖已确认的英文文案。
            draft, listing_translation_before_vision = translate_missing_listing_fields(
                draft, vision_config,
                source_file=txt_path_for_vision.name if txt_path_for_vision else "listing_translation",
            )
            image_paths = [Path(asset.path) for asset in draft.assets]
            sku_candidates = _draft_sku_candidates(draft)
            vision = analyze_product_images(
                image_paths, vision_config, txt_path=txt_path_for_vision,
                txt_content=txt_content_for_vision, sku_candidates=sku_candidates,
            ) if image_paths else {
                "available": False, "same_subject": None, "warnings": ["未上传图片，无法执行视觉分类"],
                "requires_review": True, "form_data": {}, "main_image": None,
                "size_chart_images": [], "detail_images": [], "excluded_style_references": [],
            }
            # 视觉模型可能按中文 TXT 回填中文标题/卖点；这些值不能伪装成英文栏位。
            apply_vision_form_data(
                draft,
                _filter_untranslated_vision_listing(vision.get("form_data"), draft),
                source_file=txt_path_for_vision.name if txt_path_for_vision else "vision_api",
            )
            # 视觉服务返回的中文字段也纳入同一翻译入口，配置缺失时保持英文栏位为空。
            draft, listing_translation_after_vision = translate_missing_listing_fields(
                draft, vision_config,
                source_file=txt_path_for_vision.name if txt_path_for_vision else "listing_translation",
            )
            # TXT 是商品事实字段唯一来源，图片分类不得覆盖标题、关键词或规格字段。
            image_results = vision.get("images") if isinstance(vision.get("images"), list) else []
            roles = [item.get("role") for item in image_results]
            occupied_spec_slots: set[tuple[UUID, str]] = set()
            for index, asset in enumerate(draft.assets):
                if index < len(roles):
                    # 兼容云端白底标记与本地分类器的提示字段，统一传播到资产记录。
                    asset.white_background = bool(
                        image_results[index].get("white_background")
                        or image_results[index].get("white_background_hint")
                    )
                    sku_labels = list(dict.fromkeys(
                        str(label).strip()
                        for label in (image_results[index].get("sku_labels") or [])
                        if str(label).strip() in sku_candidates
                    ))
                    asset.sku_labels = sku_labels
                    matched_sku_id = _matched_sku_id(draft, sku_labels)
                    if matched_sku_id is not None:
                        asset.sku_id = matched_sku_id
                    try:
                        role = str(roles[index])
                        if role in {
                            AssetRole.SPEC_1_IMAGE.value,
                            AssetRole.SPEC_2_IMAGE.value,
                            AssetRole.SPEC_3_IMAGE.value,
                        } and asset.sku_id is not None:
                            slot = (asset.sku_id, role)
                            # 同一 SKU 的同一规格槽位只保留首张，额外图片仍作为普通详情图保留。
                            if slot in occupied_spec_slots:
                                role = AssetRole.DETAIL.value
                            else:
                                occupied_spec_slots.add(slot)
                        asset.role = AssetRole(role)
                    except ValueError:
                        pass
            if draft.assets and not any(asset.role == AssetRole.MAIN for asset in draft.assets):
                fallback_asset = next(
                    (
                        asset for asset in draft.assets
                        if asset.role not in {
                            AssetRole.STYLE_REFERENCE, AssetRole.SKU,
                            AssetRole.SPEC_1_IMAGE, AssetRole.SPEC_2_IMAGE, AssetRole.SPEC_3_IMAGE,
                        }
                    ),
                    None,
                )
                if fallback_asset is not None:
                    fallback_asset.role = AssetRole.MAIN
            if vision.get("same_subject") is False:
                draft.conflicts.append("视觉识别发现多种商品主体，请拆分或人工确认图片归属")
            product = _save_product(db, record.batch_id, draft)
            required_fields = {
                "spu": draft.spu.value, "商品标题": draft.title.value or draft.listing.english_title.value,
                "类目 ID": draft.category_id.value, "重量": draft.weight.value,
                "包装长度": draft.package_length.value, "包装宽度": draft.package_width.value,
                "包装高度": draft.package_height.value, "品牌 ID": draft.brand_id.value,
                "SKU": draft.skus[0].sku.value if draft.skus else None,
                "价格": draft.skus[0].price.value if draft.skus else None,
                "库存": draft.skus[0].stock.value if draft.skus else None,
            }
            record.summary = {
                **(record.summary or {}), "product_ids": [str(product.id)],
                "image_count": len(draft.assets), "vision": vision,
                "light_model": light_model_audit,
                "listing_translation": {
                    "before_vision": listing_translation_before_vision,
                    "after_vision": listing_translation_after_vision,
                },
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
                record.error_message = "图片分类已完成，但低置信度或同主体判断需要人工确认"
            else:
                record.status = "completed"
                record.error_code = None
                record.error_message = None
            db.commit()
        except VisionRateLimited as error:
            record.status = "waiting_rate_limit"
            record.retry_count += 1
            record.next_retry_at = _utc_now() + timedelta(seconds=error.retry_after)
            record.error_code = error.code
            record.error_message = str(error)[:1000]
            db.commit()
            raise
        except VisionRateLimited as error:
            # 首次视觉识别限流是可恢复状态，保留文件和记录，等待维护扫描重新入队。
            record.status = "waiting_rate_limit"
            record.retry_count += 1
            record.next_retry_at = _utc_now() + timedelta(seconds=error.retry_after)
            record.error_code = error.code
            record.error_message = str(error)[:1000]
            db.commit()
            raise
        except Exception as error:
            record.status = "failed"
            record.error_code = str(error).split(":", 1)[0][:100]
            record.error_message = str(error)[:1000]
            db.commit()
            # 数据或文件校验错误不可恢复，不交给 Dramatiq 自动重试。


_STAGES: list[tuple[str, ProductStatus]] = [
    ("collect_candidates", ProductStatus.COLLECTING),
    ("rank_candidates", ProductStatus.RANKING),
    ("generate_copy", ProductStatus.GENERATING_COPY),
    ("generate_images", ProductStatus.GENERATING_IMAGES),
    ("upload_assets", ProductStatus.UPLOADING_ASSETS),
    ("export_product", ProductStatus.EXPORTING),
]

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
) -> str:
    """运行语言会改变数据源与提示词，因此必须参与 worker 阶段复用判断。"""

    payload = json.dumps({
        "product_id": product_id,
        "version": version,
        "stage": stage_name,
        "config": config_version,
        "image_text_language": ImageTextLanguage(image_text_language).value,
    }, sort_keys=True).encode()
    return hashlib.sha256(payload).hexdigest()


def _generated_role(slot: str) -> AssetRole:
    """把配置化生图槽位映射到前端稳定图片角色。"""

    return AssetRole.DETAIL


def _apply_stage_data(db, product: ProductRecord, stage_name: str, data: dict) -> None:
    """把真实阶段输出同步回商品快照和资产表。"""

    from app.api.service import sync_product_children

    draft = ProductDraft.model_validate(product.draft)
    changed = False
    if stage_name == "generate_copy":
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
        known_paths = {str(Path(asset.path).resolve()) for asset in draft.assets}
        for item in data.get("images", []):
            if not item.get("ok") or not item.get("output"):
                continue
            path = Path(item["output"]).resolve()
            if str(path) in known_paths:
                continue
            with Image.open(path) as image:
                width, height = image.size
            draft.assets.append(InputAsset(
                role=_generated_role(str(item.get("slot") or "detail")), path=str(path),
                filename=path.name, mime_type=mimetypes.guess_type(path.name)[0] or "image/jpeg",
                width=width, height=height, sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
                position=len(draft.assets),
            ))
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
        by_path = {str(Path(record.storage_path).resolve()): record for record in records}
        for item in uploaded:
            local_path = item.get("local_path")
            record = by_path.get(str(Path(local_path).resolve())) if local_path else None
            if not record:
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
    white_main_record = next(
        (item for item in unique_verified if "white_background" in (item.processing_requirements or [])),
        None,
    )
    main_record = white_main_record or next(
        (item for item in unique_verified if item.role == "main"),
        (unique_verified[0] if unique_verified else None),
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
    return VerifiedAssetUrls(
        main=main, sku_by_id=sku_by_id,
        spec_images_by_sku=spec_images_by_sku,
        spec_requested_by_sku=spec_requested_by_sku,
        carousel=ordered_urls, details=ordered_urls,
        verified=bool(ordered_urls and all(item.public_verified for item in ordered_records)),
    )


def _export_finished_batch(db, batch: BatchRecord) -> set[str] | None:
    """所有商品进入终态后幂等生成批次与单商品 Excel 产物。"""

    products = db.scalars(select(ProductRecord).where(ProductRecord.batch_id == batch.id)).all()
    terminal = {
        ProductStatus.COMPLETED.value, ProductStatus.COMPLETED_WITH_BLOCKERS.value,
        ProductStatus.FAILED.value, ProductStatus.CANCELLED.value,
    }
    if not products or any(item.status not in terminal for item in products):
        return None
    drafts = [ProductDraft.model_validate(item.draft) for item in products]
    assets_by_product: dict[str, VerifiedAssetUrls] = {}
    for product in products:
        records = db.scalars(select(AssetRecord).where(AssetRecord.product_id == product.id).order_by(AssetRecord.position)).all()
        assets_by_product[str(product.id)] = _verified_asset_urls(records)

    output_dir = get_settings().storage_root / "batches" / str(batch.id) / "artifacts"
    platform_template = get_platform_template(batch.template_key)
    report = export_batch(
        str(batch.id), drafts, assets_by_product, output_dir,
        platform_template.template_path, platform_template.mapping_path,
    )
    # 导出校验报告是商品是否真正可导入的唯一依据；按商品聚合错误，避免
    # worker 仅凭阶段成功就把缺少图片或事实字段的商品标为 completed。
    blocked_product_ids = {
        str(issue.get("product_id"))
        for issue in report.get("issues", [])
        if issue.get("level") == "error" and issue.get("product_id")
    }
    artifact_specs = [
        ("batch_import_ready", Path(report["artifacts"]["ready"]), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"),
        ("batch_full_draft", Path(report["artifacts"]["full"]), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"),
        ("batch_validation_report", Path(report["artifacts"]["report"]), "application/json"),
    ]
    for kind, path, mime in artifact_specs:
        exists = db.scalar(select(ArtifactRecord).where(ArtifactRecord.batch_id == batch.id, ArtifactRecord.kind == kind))
        if exists:
            exists.storage_path = str(path.resolve())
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

    # 单商品文件沿用相同校验逻辑，每个文件包含该商品全部 SKU。
    for draft in drafts:
        product_dir = output_dir / "products" / str(draft.id)
        single = export_batch(
            str(draft.id), [draft], assets_by_product, product_dir,
            platform_template.template_path, platform_template.mapping_path,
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
        copy_path = product_dir / "优化文案.txt"
        copy_path.write_text("\n\n".join([
            "【英文标题】\n" + str(draft.listing.english_title.value or ""),
            "【五点描述】\n" + "\n".join(
                f"{index}. {item.value or ''}" for index, item in enumerate(draft.listing.bullet_points, 1)
            ),
            "【产品描述】\n" + str(draft.listing.description.value or ""),
            "【搜索词】\n" + str(draft.listing.search_terms.value or ""),
        ]), encoding="utf-8")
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


@dramatiq.actor(
    queue_name="pipeline", max_retries=3, min_backoff=5000, max_backoff=60000,
    throws=(PermanentPipelineError,),
)
def run_product(product_id: str) -> None:
    """按阶段推进单个商品；成功记录存在时直接复用。"""

    with SessionLocal() as db:
        product = db.get(ProductRecord, UUID(product_id))
        if not product or product.status in {ProductStatus.COMPLETED.value, ProductStatus.CANCELLED.value}:
            return
        batch = db.get(BatchRecord, product.batch_id)
        lock_key = None
        lock_held = False
        if db.bind and db.bind.dialect.name == "postgresql":
            lock_key = int.from_bytes(product.id.bytes[:8], byteorder="big", signed=True)
            if not db.scalar(text("SELECT pg_try_advisory_lock(:key)"), {"key": lock_key}):
                return
            lock_held = True

        def release_product_lock() -> None:
            nonlocal lock_held
            if lock_held and lock_key is not None:
                db.execute(text("SELECT pg_advisory_unlock(:key)"), {"key": lock_key})
                lock_held = False

        step = None
        attempt_record = None
        try:
            for stage_name, product_status in _STAGES:
                step = None
                attempt_record = None
                db.refresh(product)
                if product.status == ProductStatus.CANCELLED.value:
                    break
                config_version = batch.config_version if batch else "v1"
                image_text_language = (
                    ImageTextLanguage(batch.image_text_language)
                    if batch else ImageTextLanguage.EN
                )
                key = _stage_idempotency_key(
                    product_id, product.version, stage_name,
                    config_version, image_text_language,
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
                product.status = product_status.value
                draft = ProductDraft.model_validate(product.draft)
                draft.status = product_status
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
                context = context_from_product(
                    current_draft,
                    get_settings().storage_root / "batches" / str(product.batch_id) / "pipeline" / "products" / str(product.id),
                    config_version=config_version,
                    image_text_language=image_text_language,
                )
                result = _STAGE_HANDLERS[stage_name](context)
                if result.status == StepStatus.FAILED:
                    messages = "; ".join(issue.message for issue in result.issues) or "阶段执行失败"
                    permanent_codes = {"TOP10_INCOMPLETE", "INPUT_FILE_MISSING", "INVALID_IMAGE", "IMAGE_GENERATION_FAILED"}
                    error_type = PermanentPipelineError if any(issue.code in permanent_codes for issue in result.issues) else RuntimeError
                    raise error_type(messages)
                _apply_stage_data(db, product, stage_name, result.data)
                step.status = "succeeded"
                step.finished_at = _utc_now()
                step.duration_seconds = (step.finished_at - step.started_at).total_seconds()
                attempt_record.status = "succeeded"
                attempt_record.lease_expires_at = None
                db.commit()
        except VisionRateLimited as error:
            # 限流不能让商品变成永久失败；下次 worker 扫描会从当前阶段恢复。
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
            if step is not None and attempt_record is not None and step.name == "generate_images" and step.attempt < 2:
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
            db.commit()
            release_product_lock()
            return
        except Exception as error:
            # 失败阶段保留错误信息，重试时可从该阶段重新执行，而不是留下 running 孤儿记录。
            if step is not None:
                step.status = "failed"
                step.error_code = type(error).__name__[:100]
                step.error_message = str(error)[:1000]
                step.finished_at = _utc_now()
            if attempt_record is not None:
                attempt_record.status = "failed"
                attempt_record.lease_expires_at = None
                attempt_record.error = {"type": type(error).__name__, "message": str(error)[:1000]}
            product.status = ProductStatus.FAILED.value
            draft = ProductDraft.model_validate(product.draft)
            draft.status = ProductStatus.FAILED
            draft.last_error = str(error)[:1000]
            product.draft = draft.model_dump(mode="json")
            if batch:
                # 失败也要聚合回批次，避免前端 SSE 永久看到旧的 queued/running 状态。
                statuses = [ProductStatus(value) for value in db.scalars(
                    select(ProductRecord.status).where(ProductRecord.batch_id == batch.id)
                ).all()]
                batch.status = aggregate_batch_status(statuses).value
            db.commit()
            release_product_lock()
            raise

        db.refresh(product)
        if product.status != ProductStatus.CANCELLED.value and product.status != ProductStatus.FAILED.value:
            # 先进入 completed，批次导出完成后再依据报告回写 blockers。
            product.status = ProductStatus.COMPLETED.value
            draft = ProductDraft.model_validate(product.draft)
            draft.status = ProductStatus.COMPLETED
            draft.last_error = None
            product.draft = draft.model_dump(mode="json")
        if batch:
            # 最后一个终态商品触发批次导出，导出报告再决定每个商品是否阻塞。
            blocked_ids = _export_finished_batch(db, batch)
            if blocked_ids is not None:
                blocked_uuid_ids = {UUID(value) for value in blocked_ids}
                batch_products = db.scalars(select(ProductRecord).where(ProductRecord.batch_id == batch.id)).all()
                for item in batch_products:
                    # 失败/取消是独立终态，不能被导出阻塞结果覆盖；只有阶段成功
                    # 但缺少导入条件的商品才转换为 completed_with_blockers。
                    if item.status == ProductStatus.COMPLETED.value and item.id in blocked_uuid_ids:
                        item.status = ProductStatus.COMPLETED_WITH_BLOCKERS.value
                        item_draft = ProductDraft.model_validate(item.draft)
                        item_draft.status = ProductStatus.COMPLETED_WITH_BLOCKERS
                        item.draft = item_draft.model_dump(mode="json")
            statuses = [ProductStatus(value) for value in db.scalars(
                select(ProductRecord.status).where(ProductRecord.batch_id == batch.id)
            ).all()]
            batch.status = aggregate_batch_status(statuses).value
        db.commit()
        release_product_lock()


@dramatiq.actor(queue_name="maintenance", max_retries=2, min_backoff=5000)
def recover_stale_jobs() -> int:
    """依据 PostgreSQL 恢复 Redis 丢失的导入、排队任务和过期租约。"""

    try:
        recover_stale_jobs.send_with_options(delay=15_000)
    except Exception:
        # 当前维护轮次仍照常处理；API 重启时还会再次投递扫描任务。
        pass
    now = _utc_now()
    product_ids: set[UUID] = set()
    import_ids: set[UUID] = set()
    single_job_ids: set[UUID] = set()
    with SessionLocal() as db:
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
        single_job_ids.update(item.id for item in queued_single_jobs)
        pending_imports = db.scalars(select(ImportRecord).where(ImportRecord.status == "pending")).all()
        import_ids.update(item.id for item in pending_imports)
        stale_imports = db.scalars(select(ImportRecord).where(
            ImportRecord.status == "parsing",
            ImportRecord.updated_at < now - timedelta(minutes=15),
        )).all()
        for item in stale_imports:
            item.status = "pending"
            item.error_code = "PARSING_LEASE_EXPIRED"
            item.error_message = "解析进程中断，任务已自动重新入队"
            import_ids.add(item.id)
        queued = db.scalars(select(ProductRecord).where(ProductRecord.status == ProductStatus.QUEUED.value)).all()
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
            if not product or product.status == ProductStatus.CANCELLED.value:
                continue
            attempt.status = "failed"
            attempt.lease_expires_at = None
            attempt.error = {"type": "LEASE_EXPIRED", "message": "worker 租约过期，任务已重新入队"}
            step.status = "failed"
            step.error_code = "LEASE_EXPIRED"
            step.error_message = "worker 租约过期，任务已重新入队"
            product.status = ProductStatus.QUEUED.value
            draft = ProductDraft.model_validate(product.draft)
            draft.status = ProductStatus.QUEUED
            product.draft = draft.model_dump(mode="json")
            product_ids.add(product.id)
        db.commit()
    for import_id in import_ids:
        parse_import.send(str(import_id))
    for product_id in product_ids:
        run_product.send(str(product_id))
    for job_id in single_job_ids:
        run_single_image_job.send(str(job_id))
    return len(import_ids) + len(product_ids) + len(single_job_ids)


# 单图任务包含采集和六张图片生成，必须长于单次 HTTP 超时与图片级重试总和。
# 图片请求自身仍有明确超时；这里防止 Dramatiq 默认 10 分钟在半途中异步终止任务。
@dramatiq.actor(
    queue_name="single-image", max_retries=0, min_backoff=15000, max_backoff=60000,
    time_limit=90 * 60 * 1000,
)
def run_single_image_job(job_id: str) -> None:
    """执行可恢复单图任务；延迟重试由数据库 next_retry_at 扫描恢复。"""

    from app.single_image_generation.service import execute_single_image_job

    execute_single_image_job(UUID(job_id))
