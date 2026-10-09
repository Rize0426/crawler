"""API 应用服务：集中处理数据库映射、乐观锁和批次聚合。"""

from __future__ import annotations

from pathlib import Path
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.orm import Session, selectinload

from app.api.schemas import BatchDetail, BatchSummary
from app.db.models import AssetRecord, BatchRecord, ProductRecord, SkuRecord
from app.domain.contracts import BatchStatus, ProductDraft, ProductStatus
from app.domain.state_machine import aggregate_batch_status


def product_from_record(record: ProductRecord) -> ProductDraft:
    draft = ProductDraft.model_validate(record.draft)
    # 将已验证 OSS 地址注入响应快照，避免前端再次拼接本地路径。
    records = {item.id: item for item in getattr(record, "assets", [])}
    for asset in draft.assets:
        stored = records.get(asset.id)
        if stored:
            asset.public_url = stored.public_url if stored.public_verified else None
            asset.public_verified = bool(stored.public_verified and stored.public_url)
    return draft


def sync_product_children(db: Session, record: ProductRecord, draft: ProductDraft) -> None:
    """快照写入后同步 SKU 明细，确保行数统计与导出查询一致。"""

    for sku in list(record.skus):
        db.delete(sku)
    record.skus = [
        SkuRecord(
            id=item.id, product_id=record.id, position=index,
            sku=item.sku.value, data=item.model_dump(mode="json"),
        )
        for index, item in enumerate(draft.skus)
    ]
    # 在重建子记录前保留已上传的公网地址，避免普通商品编辑把 OSS 结果清空。
    existing_assets = {item.id: item for item in record.assets}
    for asset in list(record.assets):
        db.delete(asset)
    record.assets = [
        AssetRecord(
            id=item.id, product_id=record.id, role=item.role.value, storage_path=item.path,
            sku_id=item.sku_id, position=item.position,
            processing_requirements=[
                *item.processing_requirements,
                *(["white_background"] if item.white_background else []),
            ],
            mime_type=item.mime_type, size_bytes=Path(item.path).stat().st_size,
            sha256=item.sha256,
            public_url=(
                item.public_url
                if item.public_verified and item.public_url
                else (
                    existing_assets[item.id].public_url
                    if item.id in existing_assets
                    and existing_assets[item.id].public_verified
                    and existing_assets[item.id].public_url
                    and existing_assets[item.id].sha256 == item.sha256
                    else None
                )
            ),
            public_verified=bool(
                item.public_verified
                or (
                    item.id in existing_assets
                    and existing_assets[item.id].public_verified
                    and existing_assets[item.id].sha256 == item.sha256
                )
            ),
        )
        for item in draft.assets
    ]


def batch_detail(db: Session, batch_id: UUID) -> BatchDetail:
    record = db.scalar(
        select(BatchRecord).where(BatchRecord.id == batch_id).options(selectinload(BatchRecord.products))
    )
    if not record:
        raise HTTPException(status_code=404, detail="批次不存在")
    products = [product_from_record(product) for product in record.products]
    return BatchDetail(
        id=record.id,
        name=record.name,
        status=BatchStatus(record.status),
        product_count=len(products),
        sku_count=sum(len(product.skus) for product in products),
        platform=record.platform, marketplace=record.marketplace,
        language=record.language, template_key=record.template_key,
        product_source=getattr(record, "product_source", "amazon"),
        image_text_language=record.image_text_language,
        products=products,
    )


def batch_summaries(db: Session) -> list[BatchSummary]:
    records = db.scalars(select(BatchRecord).order_by(BatchRecord.created_at.desc())).all()
    results: list[BatchSummary] = []
    for record in records:
        product_count = db.scalar(select(func.count()).select_from(ProductRecord).where(ProductRecord.batch_id == record.id)) or 0
        sku_count = db.scalar(
            select(func.count()).select_from(SkuRecord).join(ProductRecord).where(ProductRecord.batch_id == record.id)
        ) or 0
        results.append(BatchSummary(
            id=record.id, name=record.name, status=BatchStatus(record.status),
            product_count=product_count, sku_count=sku_count,
            platform=record.platform, marketplace=record.marketplace,
            language=record.language, template_key=record.template_key,
            product_source=getattr(record, "product_source", "amazon"),
            image_text_language=record.image_text_language,
        ))
    return results


def refresh_batch_status(db: Session, batch_id: UUID) -> BatchStatus:
    batch = db.get(BatchRecord, batch_id)
    if not batch:
        raise HTTPException(status_code=404, detail="批次不存在")
    statuses = [ProductStatus(value) for value in db.scalars(
        select(ProductRecord.status).where(ProductRecord.batch_id == batch_id)
    ).all()]
    status = aggregate_batch_status(statuses)
    batch.status = status.value
    return status
