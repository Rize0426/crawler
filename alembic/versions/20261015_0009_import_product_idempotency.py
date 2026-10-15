"""Prevent one imported payload from creating duplicate products.

Revision ID: 20261015_0009
"""

from alembic import op
import sqlalchemy as sa


revision = "20261015_0009"
down_revision = "20261015_0008"
branch_labels = None
depends_on = None


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    constraints = {item["name"] for item in inspector.get_unique_constraints("products")}
    if "uq_products_batch_input_hash" not in constraints:
        op.create_unique_constraint(
            "uq_products_batch_input_hash", "products", ["batch_id", "input_hash"],
        )


def downgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    constraints = {item["name"] for item in inspector.get_unique_constraints("products")}
    if "uq_products_batch_input_hash" in constraints:
        op.drop_constraint("uq_products_batch_input_hash", "products", type_="unique")
