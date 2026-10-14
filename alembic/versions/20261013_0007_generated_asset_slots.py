"""Persist generated asset identity independently of file names."""

from alembic import op
import sqlalchemy as sa

revision = "20261013_0007"
down_revision = "20261012_0006"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("assets", sa.Column("origin", sa.String(20), server_default="upload", nullable=False))
    op.add_column("assets", sa.Column("slot", sa.String(80), nullable=True))


def downgrade() -> None:
    op.drop_column("assets", "slot")
    op.drop_column("assets", "origin")
