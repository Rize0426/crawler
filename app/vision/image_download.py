"""Bounded image transfers and an atomic, product-scoped payload cache."""

from __future__ import annotations

import hashlib
import threading
import time
import uuid
from contextlib import contextmanager
from io import BytesIO
from pathlib import Path
from typing import Callable, Iterator

from PIL import Image

from app.io_utils import atomic_output_path
from app.settings import get_settings


DOWNLOAD_CONCURRENCY = 4
THUMBNAIL_CONCURRENCY = 3
_local_gate = threading.BoundedSemaphore(DOWNLOAD_CONCURRENCY)
_cache_locks = [threading.Lock() for _ in range(64)]


@contextmanager
def image_download_slot(*, wait_seconds: float = 60) -> Iterator[None]:
    """Share transfer slots across workers; retain a local cap during Redis outages."""

    from redis import Redis

    deadline = time.monotonic() + wait_seconds
    token = uuid.uuid4().hex
    key = ""
    client = None
    try:
        client = Redis.from_url(
            get_settings().redis_url, socket_connect_timeout=0.4,
            socket_timeout=0.4, decode_responses=True,
        )
        while not key:
            for index in range(DOWNLOAD_CONCURRENCY):
                candidate = f"crawler:reference-download:{index}"
                if client.set(candidate, token, nx=True, ex=90):
                    key = candidate
                    break
            if not key:
                if time.monotonic() >= deadline:
                    raise TimeoutError("Reference image download slots are busy")
                time.sleep(0.1)
    except TimeoutError:
        if client is not None:
            client.close()
        raise
    except Exception:
        if client is not None:
            client.close()
        client = None

    try:
        if client is None:
            if not _local_gate.acquire(timeout=max(0, deadline - time.monotonic())):
                raise TimeoutError("Local reference image download slots are busy")
            try:
                yield
            finally:
                _local_gate.release()
        else:
            yield
    finally:
        if client is not None:
            try:
                client.eval(
                    "if redis.call('get', KEYS[1]) == ARGV[1] then "
                    "return redis.call('del', KEYS[1]) else return 0 end",
                    1, key, token,
                )
            except Exception:
                pass
            client.close()


def cached_image_payload(
    url: str, cache_dir: Path, fetch: Callable[[str], tuple[bytes, int]],
) -> tuple[bytes, int, bool]:
    """Cache exact URLs only; never substitute a low-resolution derivative."""

    digest = hashlib.sha256(url.encode("utf-8")).hexdigest()
    target = cache_dir / f"{digest}.image"
    with _cache_locks[int(digest[:8], 16) % len(_cache_locks)]:
        if target.is_file():
            try:
                payload = target.read_bytes()
                with Image.open(BytesIO(payload)) as image:
                    image.verify()
                return payload, 0, True
            except (OSError, ValueError, SyntaxError):
                target.unlink(missing_ok=True)
        payload, attempts = fetch(url)
        with Image.open(BytesIO(payload)) as image:
            image.verify()
        with atomic_output_path(target) as temporary:
            temporary.write_bytes(payload)
        return payload, attempts, False
