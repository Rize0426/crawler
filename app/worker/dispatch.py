"""Database claims make duplicate delivery safe across API and recovery scans."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from uuid import UUID, uuid4

from sqlalchemy import select

from app.db.models import BatchRecord, ProductRecord
from app.db.session import SessionLocal


logger = logging.getLogger(__name__)
DISPATCH_LEASE_SECONDS = 120


def prepare_product_dispatch(product: ProductRecord, *, new_run: bool = False, now: datetime | None = None) -> str | None:
    """Call while holding the product row lock, then commit before publishing."""

    now = now or datetime.now(timezone.utc)
    if product.status != "queued":
        return None
    if new_run:
        product.dispatch_token = None
        product.dispatch_expires_at = None
        product.retry_state = {}
    if product.dispatch_expires_at is not None and product.dispatch_expires_at > now:
        return None
    # Reuse an unconsumed token if the broker lost the original message. A
    # duplicate delivered after consumption cannot start a later retry round.
    product.dispatch_token = product.dispatch_token or uuid4().hex
    product.dispatch_expires_at = now + timedelta(seconds=DISPATCH_LEASE_SECONDS)
    return product.dispatch_token


def publish_product_dispatch(product_id: UUID, token: str) -> bool:
    from app.worker.actors import run_product

    try:
        run_product.send(str(product_id), token)
        return True
    except Exception:
        # The broker may have accepted the message before losing the reply.
        # Keep the claim until expiry; recovery will reuse the same token.
        logger.exception("Product dispatch deferred after broker error: %s", product_id)
        return False


def dispatch_queued_product(product_id: UUID) -> bool:
    with SessionLocal() as db:
        product = db.scalar(select(ProductRecord).where(
            ProductRecord.id == product_id,
        ).with_for_update())
        if product is None:
            return False
        batch = db.get(BatchRecord, product.batch_id)
        cancel_requested_at = getattr(batch, "cancel_requested_at", None)
        if batch is None or isinstance(cancel_requested_at, datetime):
            product.dispatch_token = None
            product.dispatch_expires_at = None
            db.commit()
            return False
        token = prepare_product_dispatch(product)
        if token is None:
            return False
        db.commit()
    return publish_product_dispatch(product_id, token)
