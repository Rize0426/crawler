"""增加单图任务、文件鉴权、图片语言和限流恢复字段。

Revision ID: 20260917_0003
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision = "20260917_0003"
down_revision = "20260916_0002"
branch_labels = None
depends_on = None


def _columns(table: str) -> set[str]:
    return {item["name"] for item in sa.inspect(op.get_bind()).get_columns(table)}


def _tables() -> set[str]:
    return set(sa.inspect(op.get_bind()).get_table_names())


def upgrade() -> None:
    """以兼容默认值升级现有批次，并创建可恢复单图任务表。"""

    if "image_text_language" not in _columns("batches"):
        op.add_column("batches", sa.Column("image_text_language", sa.String(10), nullable=False, server_default="en"))
    if "retry_count" not in _columns("imports"):
        op.add_column("imports", sa.Column("retry_count", sa.Integer(), nullable=False, server_default="0"))
    if "next_retry_at" not in _columns("imports"):
        op.add_column("imports", sa.Column("next_retry_at", sa.DateTime(timezone=True), nullable=True))
    for field in ("package_length", "package_width", "package_height"):
        op.execute(sa.text(f"""
            UPDATE products
            SET draft = jsonb_set(
                draft,
                '{{{field},value}}',
                to_jsonb(((draft #>> '{{{field},value}}')::numeric * 10)),
                true
            )
            WHERE draft #>> '{{measurement_schema_version}}' IS NULL
              AND draft #>> '{{{field},value}}' ~ '^-?[0-9]+(?:\\.[0-9]+)?$'
        """))
    op.execute(sa.text("""
        UPDATE products
        SET draft = jsonb_set(draft, '{measurement_schema_version}', '"mm-v1"'::jsonb, true)
        WHERE draft #>> '{measurement_schema_version}' IS NULL
    """))
    op.execute("UPDATE assets SET role = 'detail' WHERE role IN ('feature', 'scene')")
    op.execute("UPDATE assets SET role = 'other' WHERE role IN ('cutout', 'front', 'side', 'back', 'angle', 'package')")
    tables = _tables()
    if "single_image_jobs" not in tables:
        op.create_table(
            "single_image_jobs",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("owner_id", sa.String(120), nullable=False),
        sa.Column("status", sa.String(40), nullable=False),
        sa.Column("image_text_language", sa.String(10), nullable=False),
        sa.Column("upload_to_oss", sa.Boolean(), nullable=False),
        sa.Column("input_path", sa.Text(), nullable=False),
        sa.Column("input_filename", sa.String(255), nullable=False),
        sa.Column("input_mime_type", sa.String(100), nullable=False),
        sa.Column("result", postgresql.JSONB(), nullable=False, server_default="{}"),
        sa.Column("stage_snapshot", postgresql.JSONB(), nullable=False, server_default="{}"),
        sa.Column("retry_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("retry_slot", sa.String(80), nullable=True),
        sa.Column("next_retry_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("error_code", sa.String(100), nullable=True),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        )
    indexes = {item["name"] for item in sa.inspect(op.get_bind()).get_indexes("single_image_jobs")} if "single_image_jobs" in _tables() else set()
    if "ix_single_image_jobs_owner_id" not in indexes:
        op.create_index("ix_single_image_jobs_owner_id", "single_image_jobs", ["owner_id"])
    if "ix_single_image_jobs_status" not in indexes:
        op.create_index("ix_single_image_jobs_status", "single_image_jobs", ["status"])
    if "managed_files" not in _tables():
        op.create_table(
            "managed_files",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("owner_id", sa.String(120), nullable=False),
        sa.Column("single_image_job_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("single_image_jobs.id", ondelete="CASCADE"), nullable=False),
        sa.Column("kind", sa.String(80), nullable=False),
        sa.Column("slot", sa.String(80), nullable=True),
        sa.Column("storage_path", sa.Text(), nullable=False),
        sa.Column("filename", sa.String(255), nullable=False),
        sa.Column("mime_type", sa.String(120), nullable=False),
        sa.Column("size_bytes", sa.BigInteger(), nullable=False),
        sa.Column("sha256", sa.String(64), nullable=False),
        sa.Column("public_url", sa.Text(), nullable=True),
        sa.Column("public_verified", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        )
    indexes = {item["name"] for item in sa.inspect(op.get_bind()).get_indexes("managed_files")} if "managed_files" in _tables() else set()
    for name, columns in (
        ("ix_managed_files_owner_id", ["owner_id"]),
        ("ix_managed_files_single_image_job_id", ["single_image_job_id"]),
        ("ix_managed_files_kind", ["kind"]),
        ("ix_managed_files_sha256", ["sha256"]),
    ):
        if name not in indexes:
            op.create_index(name, "managed_files", columns)


def downgrade() -> None:
    """移除本阶段表和字段；生产执行前必须先备份任务文件。"""

    tables = _tables()
    if "managed_files" in tables:
        op.drop_table("managed_files")
    if "single_image_jobs" in tables:
        op.drop_table("single_image_jobs")
    for field in ("package_length", "package_width", "package_height"):
        op.execute(sa.text(f"""
            UPDATE products
            SET draft = jsonb_set(
                draft,
                '{{{field},value}}',
                to_jsonb(((draft #>> '{{{field},value}}')::numeric / 10)),
                true
            )
            WHERE draft #>> '{{measurement_schema_version}}' = 'mm-v1'
              AND draft #>> '{{{field},value}}' ~ '^-?[0-9]+(?:\\.[0-9]+)?$'
        """))
    op.execute("UPDATE products SET draft = draft - 'measurement_schema_version' WHERE draft #>> '{measurement_schema_version}' = 'mm-v1'")
    if "next_retry_at" in _columns("imports"):
        op.drop_column("imports", "next_retry_at")
    if "retry_count" in _columns("imports"):
        op.drop_column("imports", "retry_count")
    if "image_text_language" in _columns("batches"):
        op.drop_column("batches", "image_text_language")
