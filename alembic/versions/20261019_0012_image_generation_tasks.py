"""Add durable per-slot image generation tasks."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision = "20261019_0012"
down_revision = "20261019_0011"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "image_generation_tasks",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("product_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("products.id", ondelete="CASCADE"), nullable=False),
        sa.Column("step_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("pipeline_steps.id", ondelete="CASCADE"), nullable=False),
        sa.Column("slot", sa.String(80), nullable=False),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(40), nullable=False, server_default="queued"),
        sa.Column("attempt", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("dispatch_token", sa.String(32), nullable=True),
        sa.Column("result", postgresql.JSONB(), nullable=True),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("step_id", "slot", name="uq_image_generation_tasks_step_slot"),
    )
    op.create_index("ix_image_generation_tasks_product_id", "image_generation_tasks", ["product_id"])
    op.create_index("ix_image_generation_tasks_step_id", "image_generation_tasks", ["step_id"])
    op.create_index("ix_image_generation_tasks_status", "image_generation_tasks", ["status"])


def downgrade() -> None:
    op.drop_index("ix_image_generation_tasks_status", table_name="image_generation_tasks")
    op.drop_index("ix_image_generation_tasks_step_id", table_name="image_generation_tasks")
    op.drop_index("ix_image_generation_tasks_product_id", table_name="image_generation_tasks")
    op.drop_table("image_generation_tasks")
