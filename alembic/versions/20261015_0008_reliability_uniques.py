"""Add database backstops for logical idempotency keys.

Revision ID: 20261015_0008
"""

from alembic import op
import sqlalchemy as sa


revision = "20261015_0008"
down_revision = "20261013_0007"
branch_labels = None
depends_on = None


def _has_rows(sql: str) -> bool:
    return op.get_bind().execute(sa.text(sql)).first() is not None


def _require_clean_history() -> None:
    checks = {
        "job_attempts(step_id, attempt)": """
            SELECT 1 FROM job_attempts
            GROUP BY step_id, attempt HAVING count(*) > 1 LIMIT 1
        """,
        "artifacts(batch_id, kind)": """
            SELECT 1 FROM artifacts WHERE product_id IS NULL
            GROUP BY batch_id, kind HAVING count(*) > 1 LIMIT 1
        """,
        "artifacts(product_id, kind)": """
            SELECT 1 FROM artifacts WHERE product_id IS NOT NULL
            GROUP BY product_id, kind HAVING count(*) > 1 LIMIT 1
        """,
        "managed_files(job, kind) without slot": """
            SELECT 1 FROM managed_files WHERE slot IS NULL
            GROUP BY single_image_job_id, kind HAVING count(*) > 1 LIMIT 1
        """,
        "managed_files(job, kind, slot)": """
            SELECT 1 FROM managed_files WHERE slot IS NOT NULL
            GROUP BY single_image_job_id, kind, slot HAVING count(*) > 1 LIMIT 1
        """,
    }
    duplicates = [label for label, sql in checks.items() if _has_rows(sql)]
    if duplicates:
        raise RuntimeError(
            "Reliability unique indexes require manual duplicate review: " + ", ".join(duplicates)
        )


def upgrade() -> None:
    _require_clean_history()
    inspector = sa.inspect(op.get_bind())
    attempt_constraints = {item["name"] for item in inspector.get_unique_constraints("job_attempts")}
    if "uq_job_attempts_step_attempt" not in attempt_constraints:
        op.create_unique_constraint(
            "uq_job_attempts_step_attempt", "job_attempts", ["step_id", "attempt"],
        )

    artifact_indexes = {item["name"] for item in inspector.get_indexes("artifacts")}
    if "uq_artifacts_batch_kind" not in artifact_indexes:
        op.create_index(
            "uq_artifacts_batch_kind", "artifacts", ["batch_id", "kind"], unique=True,
            postgresql_where=sa.text("product_id IS NULL"),
        )
    if "uq_artifacts_product_kind" not in artifact_indexes:
        op.create_index(
            "uq_artifacts_product_kind", "artifacts", ["product_id", "kind"], unique=True,
            postgresql_where=sa.text("product_id IS NOT NULL"),
        )

    managed_indexes = {item["name"] for item in inspector.get_indexes("managed_files")}
    if "uq_managed_files_job_kind_without_slot" not in managed_indexes:
        op.create_index(
            "uq_managed_files_job_kind_without_slot", "managed_files",
            ["single_image_job_id", "kind"], unique=True,
            postgresql_where=sa.text("slot IS NULL"),
        )
    if "uq_managed_files_job_kind_slot" not in managed_indexes:
        op.create_index(
            "uq_managed_files_job_kind_slot", "managed_files",
            ["single_image_job_id", "kind", "slot"], unique=True,
            postgresql_where=sa.text("slot IS NOT NULL"),
        )


def downgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    managed_indexes = {item["name"] for item in inspector.get_indexes("managed_files")}
    for name in ("uq_managed_files_job_kind_slot", "uq_managed_files_job_kind_without_slot"):
        if name in managed_indexes:
            op.drop_index(name, table_name="managed_files")

    artifact_indexes = {item["name"] for item in inspector.get_indexes("artifacts")}
    for name in ("uq_artifacts_product_kind", "uq_artifacts_batch_kind"):
        if name in artifact_indexes:
            op.drop_index(name, table_name="artifacts")

    attempt_constraints = {item["name"] for item in inspector.get_unique_constraints("job_attempts")}
    if "uq_job_attempts_step_attempt" in attempt_constraints:
        op.drop_constraint("uq_job_attempts_step_attempt", "job_attempts", type_="unique")
