"""Track manual retries for generated image slots."""

from alembic import op
import sqlalchemy as sa


revision = "20261019_0013"
down_revision = "20261019_0012"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "image_generation_tasks",
        sa.Column("manual_retry", sa.Boolean(), nullable=False, server_default=sa.text("false")),
    )


def downgrade() -> None:
    op.drop_column("image_generation_tasks", "manual_retry")
