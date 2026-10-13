"""将表单尺寸从包装尺寸迁移为商品尺寸。

Revision ID: 20261012_0006
"""

from alembic import op
import sqlalchemy as sa


revision = "20261012_0006"
down_revision = "20261009_0005"
branch_labels = None
depends_on = None


_FIELDS = (
    ("package_length", "product_length"),
    ("package_width", "product_width"),
    ("package_height", "product_height"),
)


def _rename_json_fields(pairs: tuple[tuple[str, str], ...]) -> None:
    for old, new in pairs:
        op.execute(sa.text(f"""
            UPDATE products
            SET draft = (draft - '{old}') || jsonb_build_object(
                '{new}', COALESCE(draft -> '{new}', draft -> '{old}')
            )
            WHERE draft ? '{old}'
        """))
        op.execute(sa.text(f"""
            DELETE FROM product_fields old_field
            WHERE old_field.field_name = '{old}'
              AND EXISTS (
                  SELECT 1 FROM product_fields new_field
                  WHERE new_field.product_id = old_field.product_id
                    AND new_field.field_name = '{new}'
              )
        """))
        op.execute(sa.text(
            f"UPDATE product_fields SET field_name = '{new}' WHERE field_name = '{old}'"
        ))


def upgrade() -> None:
    _rename_json_fields(_FIELDS)


def downgrade() -> None:
    _rename_json_fields(tuple((new, old) for old, new in _FIELDS))
