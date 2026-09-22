"""创建网页工作台初始表结构。

Revision ID: 20260916_0001
"""

from alembic import op

from app.db.models import Base


revision = "20260916_0001"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    """由统一 SQLAlchemy 元数据创建全部初始表及约束。"""

    Base.metadata.create_all(bind=op.get_bind())


def downgrade() -> None:
    """开发演练用完整回退；生产回退前必须先备份数据库。"""

    Base.metadata.drop_all(bind=op.get_bind())
