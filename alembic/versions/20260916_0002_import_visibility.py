"""补充模板配置、导入摘要和图片归属字段。

Revision ID: 20260916_0002
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision = "20260916_0002"
down_revision = "20260916_0001"
branch_labels = None
depends_on = None


def _columns(table: str) -> set[str]:
    return {item["name"] for item in sa.inspect(op.get_bind()).get_columns(table)}


def upgrade() -> None:
    """以兼容默认值升级现有批次和资产记录。"""

    for name, column in (
        ("platform", sa.Column("platform", sa.String(40), nullable=False, server_default="amazon")),
        ("marketplace", sa.Column("marketplace", sa.String(40), nullable=False, server_default="us")),
        ("language", sa.Column("language", sa.String(40), nullable=False, server_default="en-US")),
        ("template_key", sa.Column("template_key", sa.String(80), nullable=False, server_default="amazon-us-v1")),
    ):
        if name not in _columns("batches"):
            op.add_column("batches", column)
    for name, column in (
        ("sku_id", sa.Column("sku_id", postgresql.UUID(as_uuid=True), nullable=True)),
        ("position", sa.Column("position", sa.Integer(), nullable=False, server_default="0")),
        ("processing_requirements", sa.Column("processing_requirements", postgresql.JSONB(), nullable=False, server_default="[]")),
    ):
        if name not in _columns("assets"):
            op.add_column("assets", column)
    if "ix_assets_sku_id" not in {item["name"] for item in sa.inspect(op.get_bind()).get_indexes("assets")}:
        op.create_index("ix_assets_sku_id", "assets", ["sku_id"])
    if "summary" not in _columns("imports"):
        op.add_column("imports", sa.Column("summary", postgresql.JSONB(), nullable=True))


def downgrade() -> None:
    """按依赖顺序移除本次新增列。"""

    columns = _columns
    if "summary" in columns("imports"):
        op.drop_column("imports", "summary")
    if "ix_assets_sku_id" in {item["name"] for item in sa.inspect(op.get_bind()).get_indexes("assets")}:
        op.drop_index("ix_assets_sku_id", table_name="assets")
    for name in ("processing_requirements", "position", "sku_id"):
        if name in columns("assets"):
            op.drop_column("assets", name)
    for name in ("template_key", "language", "marketplace", "platform"):
        if name in columns("batches"):
            op.drop_column("batches", name)
