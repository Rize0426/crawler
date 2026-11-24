"""Index persisted import digests without reading historical files.

Revision ID: 20261120_0017
"""

from alembic import op
import sqlalchemy as sa


revision = "20261120_0017"
down_revision = "20261102_0016"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_index(
        "ix_imports_batch_content_sha256", "imports",
        ["batch_id", sa.text("(summary ->> 'content_sha256')")],
    )


def downgrade() -> None:
    op.drop_index("ix_imports_batch_content_sha256", table_name="imports")
