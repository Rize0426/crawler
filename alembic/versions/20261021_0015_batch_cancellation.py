"""Persist batch cancellation independently from aggregate product status."""

from alembic import op
import sqlalchemy as sa


revision = "20261021_0015"
down_revision = "20261020_0014"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("batches", sa.Column("cancel_requested_at", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    op.drop_column("batches", "cancel_requested_at")
