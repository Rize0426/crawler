"""Persist product dispatch claims and independent retry budgets."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision = "20261019_0010"
down_revision = "20261015_0009"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("products", sa.Column("dispatch_token", sa.String(32), nullable=True))
    op.add_column("products", sa.Column("dispatch_expires_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("products", sa.Column(
        "retry_state", postgresql.JSONB(), server_default=sa.text("'{}'::jsonb"), nullable=False,
    ))


def downgrade() -> None:
    op.drop_column("products", "retry_state")
    op.drop_column("products", "dispatch_expires_at")
    op.drop_column("products", "dispatch_token")
