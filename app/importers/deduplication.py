"""Indexed duplicate lookup without opening previously uploaded files."""

from uuid import UUID

from sqlalchemy import and_, literal_column, or_, select
from sqlalchemy.orm import Session

from app.db.models import ImportRecord


def find_duplicate_import(
    db: Session, batch_id: UUID, content_sha256: str, *,
    processing: bool, before: ImportRecord | None = None,
) -> ImportRecord | None:
    # Keep the JSON key literal so prepared query plans can match the expression index.
    statement = select(ImportRecord).where(
        ImportRecord.batch_id == batch_id,
        ImportRecord.summary[literal_column("'content_sha256'")].astext == content_sha256,
        ImportRecord.status.in_({"pending", "parsing", "waiting_rate_limit", "completed"}),
        (ImportRecord.kind == "product_processing") if processing else (ImportRecord.kind != "product_processing"),
    )
    if before is not None:
        # A deterministic winner also handles imports created in the same transaction.
        statement = statement.where(or_(
            ImportRecord.created_at < before.created_at,
            and_(ImportRecord.created_at == before.created_at, ImportRecord.id < before.id),
        ))
    matches = db.scalars(statement.order_by(ImportRecord.created_at, ImportRecord.id).limit(1)).all()
    return next(iter(matches), None)
