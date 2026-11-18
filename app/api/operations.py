"""Dependency readiness and a recovery clock independent of the Redis queue."""

import asyncio
import logging
from datetime import datetime, timezone
from typing import Callable

from redis import Redis
from sqlalchemy import text
from starlette.concurrency import run_in_threadpool

from app.db.session import engine
from app.settings import get_settings

logger = logging.getLogger(__name__)


async def recovery_watchdog(scan: Callable[[], object], state: dict, stop: asyncio.Event,
                            interval: float = 15) -> None:
    while not stop.is_set():
        state["last_attempt_at"] = datetime.now(timezone.utc).isoformat()
        try:
            completed = await run_in_threadpool(scan)
            if completed is not False:
                state["last_success_at"] = datetime.now(timezone.utc).isoformat()
            state["error"] = None
        except Exception as error:
            # Keep the clock alive through DB/Redis outages without logging credentials.
            state["error"] = type(error).__name__
            logger.warning("Recovery scan failed: %s", type(error).__name__)
        try:
            await asyncio.wait_for(stop.wait(), timeout=interval)
        except TimeoutError:
            pass


def dependency_readiness() -> dict[str, bool]:
    checks = {"database": False, "redis": False}
    try:
        with engine.connect() as connection:
            connection.execute(text("SELECT 1"))
        checks["database"] = True
    except Exception:
        pass
    try:
        with Redis.from_url(
            get_settings().redis_url, socket_connect_timeout=1, socket_timeout=1,
        ) as client:
            checks["redis"] = bool(client.ping())
    except Exception:
        pass
    return checks
