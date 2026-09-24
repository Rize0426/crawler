"""为单图任务增加独立来源和用户商品文案字段。

Revision ID: 20260924_0004
"""

from alembic import op
import sqlalchemy as sa


revision = "20260924_0004"
down_revision = "20260917_0003"
branch_labels = None
depends_on = None


def _columns(table: str) -> set[str]:
    return {item["name"] for item in sa.inspect(op.get_bind()).get_columns(table)}


def upgrade() -> None:
    """兼容已有单图任务，并把旧语言映射迁移为默认来源。"""

    columns = _columns("single_image_jobs")
    if "product_source" not in columns:
        op.add_column(
            "single_image_jobs",
            sa.Column("product_source", sa.String(20), nullable=False, server_default="amazon"),
        )
    if "input_product_title" not in columns:
        op.add_column("single_image_jobs", sa.Column("input_product_title", sa.Text(), nullable=True))
    if "input_product_name" not in columns:
        op.add_column("single_image_jobs", sa.Column("input_product_name", sa.Text(), nullable=True))
    if "input_product_info" not in columns:
        op.add_column("single_image_jobs", sa.Column("input_product_info", sa.Text(), nullable=True))
    # 历史中文单图任务原本固定走淘宝；英文任务固定走亚马逊。
    op.execute(
        sa.text(
            "UPDATE single_image_jobs SET product_source = "
            "CASE WHEN image_text_language = 'zh-CN' THEN 'taobao' ELSE 'amazon' END"
        )
    )


def downgrade() -> None:
    """删除新增字段；执行前应确认已备份用户输入文案。"""

    columns = _columns("single_image_jobs")
    for name in ("input_product_info", "input_product_name", "input_product_title", "product_source"):
        if name in columns:
            op.drop_column("single_image_jobs", name)
