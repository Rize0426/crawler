"""视觉请求的 Redis 跨 worker 并发门禁。"""

from __future__ import annotations

import threading
import uuid
from contextlib import contextmanager
from collections.abc import Iterator

from app.settings import get_settings
from app.vision.contracts import VisionRateLimited


_local_gate = threading.BoundedSemaphore(value=2)


@contextmanager
def vision_request_slot(channel: str) -> Iterator[None]:
    """优先使用 Redis 槽位；Redis 不可用时退回进程内并发限制。"""

    settings = get_settings()
    token = uuid.uuid4().hex
    client = None
    key = ""
    redis_unavailable = False
    try:
        from redis import Redis

        client = Redis.from_url(
            settings.redis_url, socket_connect_timeout=0.4, socket_timeout=0.4,
            decode_responses=True,
        )
        for index in range(max(1, settings.vision_concurrency)):
            candidate = f"crawler:vision-slot:{channel}:{index}"
            if client.set(candidate, token, nx=True, ex=settings.vision_slot_ttl_seconds):
                key = candidate
                break
        if not key:
            raise VisionRateLimited("视觉请求并发已满", retry_after=5)
    except VisionRateLimited:
        raise
    except Exception:
        redis_unavailable = True

    if redis_unavailable:
        if not _local_gate.acquire(blocking=False):
            raise VisionRateLimited("本机视觉请求并发已满", retry_after=5)
        try:
            yield
        finally:
            _local_gate.release()
        return

    try:
        yield
    finally:
        if client is not None and key:
            try:
                client.eval(
                    "if redis.call('get', KEYS[1]) == ARGV[1] then return redis.call('del', KEYS[1]) else return 0 end",
                    1, key, token,
                )
            except Exception:
                pass
