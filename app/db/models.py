"""网页工作台数据库表。

PostgreSQL JSONB 保存可版本化的商品快照；独立明细表承载查询、审计和幂等约束。
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import BigInteger, Boolean, DateTime, Float, ForeignKey, Index, Integer, String, Text, UniqueConstraint, text
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    pass


class TimestampMixin:
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)


class BatchRecord(TimestampMixin, Base):
    __tablename__ = "batches"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    name: Mapped[str] = mapped_column(String(120))
    status: Mapped[str] = mapped_column(String(40), index=True, default="draft")
    owner_id: Mapped[str] = mapped_column(String(120), index=True, default="local")
    config_version: Mapped[str] = mapped_column(String(40), default="v1")
    platform: Mapped[str] = mapped_column(String(40), default="amazon")
    marketplace: Mapped[str] = mapped_column(String(40), default="us")
    language: Mapped[str] = mapped_column(String(40), default="en-US")
    product_source: Mapped[str] = mapped_column(String(20), default="amazon")
    image_text_language: Mapped[str] = mapped_column(String(10), default="en")
    template_key: Mapped[str] = mapped_column(String(80), default="amazon-us-v1")
    export_settings: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, server_default=text("'{}'::jsonb"))
    cancel_requested_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    products: Mapped[list["ProductRecord"]] = relationship(back_populates="batch", cascade="all, delete-orphan")


class ProductRecord(TimestampMixin, Base):
    __tablename__ = "products"
    __table_args__ = (
        UniqueConstraint("batch_id", "input_hash", name="uq_products_batch_input_hash"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    batch_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("batches.id", ondelete="CASCADE"), index=True)
    version: Mapped[int] = mapped_column(Integer, default=1)
    status: Mapped[str] = mapped_column(String(40), index=True, default="draft")
    spu: Mapped[str | None] = mapped_column(String(160), nullable=True)
    draft: Mapped[dict[str, Any]] = mapped_column(JSONB)
    input_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    dispatch_token: Mapped[str | None] = mapped_column(String(32), nullable=True)
    dispatch_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    retry_state: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, server_default=text("'{}'::jsonb"))
    stage_snapshot: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, server_default=text("'{}'::jsonb"))
    batch: Mapped[BatchRecord] = relationship(back_populates="products")
    skus: Mapped[list["SkuRecord"]] = relationship(cascade="all, delete-orphan")
    fields: Mapped[list["ProductFieldRecord"]] = relationship(cascade="all, delete-orphan")
    assets: Mapped[list["AssetRecord"]] = relationship(cascade="all, delete-orphan")


class ProductFieldRecord(TimestampMixin, Base):
    __tablename__ = "product_fields"
    __table_args__ = (UniqueConstraint("product_id", "field_name"),)

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    product_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("products.id", ondelete="CASCADE"), index=True)
    field_name: Mapped[str] = mapped_column(String(180))
    value: Mapped[dict[str, Any]] = mapped_column(JSONB)


class SkuRecord(TimestampMixin, Base):
    __tablename__ = "skus"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    product_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("products.id", ondelete="CASCADE"), index=True)
    sku: Mapped[str | None] = mapped_column(String(160), index=True, nullable=True)
    position: Mapped[int] = mapped_column(Integer)
    data: Mapped[dict[str, Any]] = mapped_column(JSONB)


class AssetRecord(TimestampMixin, Base):
    __tablename__ = "assets"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    product_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("products.id", ondelete="CASCADE"), index=True)
    role: Mapped[str] = mapped_column(String(40))
    origin: Mapped[str] = mapped_column(String(20), default="upload", server_default="upload")
    slot: Mapped[str | None] = mapped_column(String(80), nullable=True)
    sku_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True, index=True)
    position: Mapped[int] = mapped_column(Integer, default=0)
    processing_requirements: Mapped[list[str]] = mapped_column(JSONB, default=list)
    storage_path: Mapped[str] = mapped_column(Text)
    mime_type: Mapped[str] = mapped_column(String(100))
    size_bytes: Mapped[int] = mapped_column(BigInteger)
    sha256: Mapped[str] = mapped_column(String(64), index=True)
    public_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    public_verified: Mapped[bool] = mapped_column(Boolean, default=False)


class ImportRecord(TimestampMixin, Base):
    __tablename__ = "imports"
    __table_args__ = (
        Index("ix_imports_batch_content_sha256", "batch_id", text("(summary ->> 'content_sha256')")),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    batch_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("batches.id", ondelete="CASCADE"), index=True)
    status: Mapped[str] = mapped_column(String(40), default="pending")
    kind: Mapped[str] = mapped_column(String(40))
    original_name: Mapped[str] = mapped_column(String(255))
    storage_path: Mapped[str] = mapped_column(Text)
    error_code: Mapped[str | None] = mapped_column(String(100), nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    summary: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    retry_count: Mapped[int] = mapped_column(Integer, default=0)
    next_retry_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class PipelineStepRecord(TimestampMixin, Base):
    __tablename__ = "pipeline_steps"
    __table_args__ = (UniqueConstraint("product_id", "name", "idempotency_key"),)

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    product_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("products.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(60))
    status: Mapped[str] = mapped_column(String(40), index=True)
    attempt: Mapped[int] = mapped_column(Integer, default=0)
    idempotency_key: Mapped[str] = mapped_column(String(64))
    config_version: Mapped[str] = mapped_column(String(40), default="v1")
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    duration_seconds: Mapped[float | None] = mapped_column(Float, nullable=True)
    error_code: Mapped[str | None] = mapped_column(String(100), nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)


class JobAttemptRecord(TimestampMixin, Base):
    __tablename__ = "job_attempts"
    __table_args__ = (UniqueConstraint("step_id", "attempt", name="uq_job_attempts_step_attempt"),)

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    step_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("pipeline_steps.id", ondelete="CASCADE"), index=True)
    attempt: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(40))
    worker_id: Mapped[str | None] = mapped_column(String(160), nullable=True)
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    error: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)


class ImageGenerationTaskRecord(TimestampMixin, Base):
    __tablename__ = "image_generation_tasks"
    __table_args__ = (UniqueConstraint("step_id", "slot", name="uq_image_generation_tasks_step_slot"),)

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    product_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("products.id", ondelete="CASCADE"), index=True)
    step_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("pipeline_steps.id", ondelete="CASCADE"), index=True)
    slot: Mapped[str] = mapped_column(String(80))
    position: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(40), index=True, default="queued")
    attempt: Mapped[int] = mapped_column(Integer, default=0)
    manual_retry: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("false"))
    dispatch_token: Mapped[str | None] = mapped_column(String(32), nullable=True)
    result: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    progress: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)


class ArtifactRecord(TimestampMixin, Base):
    __tablename__ = "artifacts"
    __table_args__ = (
        Index(
            "uq_artifacts_batch_kind", "batch_id", "kind", unique=True,
            postgresql_where=text("product_id IS NULL"),
        ),
        Index(
            "uq_artifacts_product_kind", "product_id", "kind", unique=True,
            postgresql_where=text("product_id IS NOT NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    batch_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("batches.id", ondelete="CASCADE"), nullable=True, index=True)
    product_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("products.id", ondelete="CASCADE"), nullable=True, index=True)
    kind: Mapped[str] = mapped_column(String(80))
    storage_path: Mapped[str] = mapped_column(Text)
    filename: Mapped[str] = mapped_column(String(255))
    mime_type: Mapped[str] = mapped_column(String(120))
    sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)


class ValidationIssueRecord(TimestampMixin, Base):
    __tablename__ = "validation_issues"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    batch_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("batches.id", ondelete="CASCADE"), index=True)
    product_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("products.id", ondelete="CASCADE"), nullable=True, index=True)
    level: Mapped[str] = mapped_column(String(20))
    code: Mapped[str] = mapped_column(String(100))
    message: Mapped[str] = mapped_column(Text)
    sku: Mapped[str | None] = mapped_column(String(160), nullable=True)
    field: Mapped[str | None] = mapped_column(String(180), nullable=True)
    excel_row: Mapped[int | None] = mapped_column(Integer, nullable=True)


class SingleImageJobRecord(TimestampMixin, Base):
    """可恢复的单图生图任务，阶段结果使用 JSONB 快照保存。"""

    __tablename__ = "single_image_jobs"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    owner_id: Mapped[str] = mapped_column(String(120), index=True, default="local")
    status: Mapped[str] = mapped_column(String(40), index=True, default="queued")
    # 来源和图片文案语言分开保存，便于亚马逊中文任务重试时复用同一检索来源。
    product_source: Mapped[str] = mapped_column(String(20), default="amazon")
    image_text_language: Mapped[str] = mapped_column(String(10), default="en")
    input_product_title: Mapped[str | None] = mapped_column(Text, nullable=True)
    input_product_name: Mapped[str | None] = mapped_column(Text, nullable=True)
    input_product_info: Mapped[str | None] = mapped_column(Text, nullable=True)
    upload_to_oss: Mapped[bool] = mapped_column(Boolean, default=False)
    input_path: Mapped[str] = mapped_column(Text)
    input_filename: Mapped[str] = mapped_column(String(255))
    input_mime_type: Mapped[str] = mapped_column(String(100))
    result: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    stage_snapshot: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    retry_count: Mapped[int] = mapped_column(Integer, default=0)
    retry_slot: Mapped[str | None] = mapped_column(String(80), nullable=True)
    next_retry_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    error_code: Mapped[str | None] = mapped_column(String(100), nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    files: Mapped[list["ManagedFileRecord"]] = relationship(cascade="all, delete-orphan")


class ManagedFileRecord(TimestampMixin, Base):
    """通过所有权校验访问的单图输入、参考图和生成结果。"""

    __tablename__ = "managed_files"
    __table_args__ = (
        Index(
            "uq_managed_files_job_kind_without_slot", "single_image_job_id", "kind", unique=True,
            postgresql_where=text("slot IS NULL"),
        ),
        Index(
            "uq_managed_files_job_kind_slot", "single_image_job_id", "kind", "slot", unique=True,
            postgresql_where=text("slot IS NOT NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    owner_id: Mapped[str] = mapped_column(String(120), index=True)
    single_image_job_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("single_image_jobs.id", ondelete="CASCADE"), index=True
    )
    kind: Mapped[str] = mapped_column(String(80), index=True)
    slot: Mapped[str | None] = mapped_column(String(80), nullable=True)
    storage_path: Mapped[str] = mapped_column(Text)
    filename: Mapped[str] = mapped_column(String(255))
    mime_type: Mapped[str] = mapped_column(String(120))
    size_bytes: Mapped[int] = mapped_column(BigInteger)
    sha256: Mapped[str] = mapped_column(String(64), index=True)
    public_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    public_verified: Mapped[bool] = mapped_column(Boolean, default=False)
