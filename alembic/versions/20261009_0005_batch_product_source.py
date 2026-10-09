"""拆分批次商品来源、生成语言与发布模板。

Revision ID: 20261009_0005
"""

from alembic import op
import sqlalchemy as sa


revision = "20261009_0005"
down_revision = "20260924_0004"
branch_labels = None
depends_on = None


def _columns(table: str) -> set[str]:
    return {item["name"] for item in sa.inspect(op.get_bind()).get_columns(table)}


def upgrade() -> None:
    columns = _columns("batches")
    if "product_source" not in columns:
        op.add_column(
            "batches",
            sa.Column("product_source", sa.String(20), nullable=False, server_default="amazon"),
        )
    # 旧批次曾用生成语言隐式选择来源，迁移时保留其原有执行行为。
    op.execute(sa.text(
        "UPDATE batches SET product_source = "
        "CASE WHEN image_text_language = 'zh-CN' THEN 'taobao' ELSE 'amazon' END"
    ))


def downgrade() -> None:
    if "product_source" in _columns("batches"):
        op.drop_column("batches", "product_source")
