"""Batch collection read endpoint, kept separate from workflow mutation routes."""

from typing import Annotated

from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from app.api.dependencies import current_user_id
from app.api.schemas import BatchSummary
from app.api.service import batch_summaries
from app.db.session import get_db


router = APIRouter(prefix="/api/v1")
Db = Annotated[Session, Depends(get_db)]
User = Annotated[str, Depends(current_user_id)]


@router.get("/batches", response_model=list[BatchSummary])
def list_batches(
    db: Db, user_id: User,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> list[BatchSummary]:
    return batch_summaries(db, user_id, limit=limit, offset=offset)
