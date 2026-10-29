"""Limit image requests across workers independently of text/vision requests."""

from __future__ import annotations

import threading
import time
import uuid
import logging
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager

from app.diagnostics import diagnostic_phase
from app.settings import get_settings
from app.vision.contracts import VisionRateLimited


_local_gates: dict[int, threading.BoundedSemaphore] = {}
_local_product_gates: dict[str, threading.Lock] = {}
_local_lock = threading.Lock()
_local_circuit_failures = 0
_local_circuit_open_until = 0.0
logger = logging.getLogger(__name__)


class ImageGenerationCancelled(RuntimeError):
    """Raised at an image request safe point after its parent job is cancelled."""


def _circuit_settings() -> tuple[int, int]:
    settings = get_settings()
    return (
        max(1, int(getattr(settings, "image_circuit_failure_threshold", 3))),
        max(5, int(getattr(settings, "image_circuit_cooldown_seconds", 60))),
    )


def image_service_circuit_open() -> bool:
    """Return whether recent upstream failures temporarily stop new image calls."""

    global _local_circuit_open_until
    now = time.monotonic()
    try:
        from redis import Redis

        client = Redis.from_url(
            get_settings().redis_url, socket_connect_timeout=0.4, socket_timeout=0.4,
            decode_responses=True,
        )
        value = client.exists("crawler:image-circuit:open")
        return value is True or (isinstance(value, int) and value > 0)
    except Exception:
        with _local_lock:
            if _local_circuit_open_until <= now:
                _local_circuit_open_until = 0.0
                return False
            return True


def record_image_service_failure() -> None:
    """Count a failed upstream request and open a short shared circuit."""

    global _local_circuit_failures, _local_circuit_open_until
    threshold, cooldown = _circuit_settings()
    try:
        from redis import Redis

        client = Redis.from_url(
            get_settings().redis_url, socket_connect_timeout=0.4, socket_timeout=0.4,
            decode_responses=True,
        )
        failures = int(client.incr("crawler:image-circuit:failures"))
        client.expire("crawler:image-circuit:failures", cooldown)
        if failures >= threshold:
            client.set("crawler:image-circuit:open", "1", ex=cooldown)
    except Exception:
        with _local_lock:
            _local_circuit_failures += 1
            if _local_circuit_failures >= threshold:
                _local_circuit_open_until = time.monotonic() + cooldown


def record_image_service_success() -> None:
    """Close the circuit after a successful upstream response."""

    global _local_circuit_failures, _local_circuit_open_until
    try:
        from redis import Redis

        client = Redis.from_url(
            get_settings().redis_url, socket_connect_timeout=0.4, socket_timeout=0.4,
            decode_responses=True,
        )
        client.delete("crawler:image-circuit:failures", "crawler:image-circuit:open")
    except Exception:
        with _local_lock:
            _local_circuit_failures = 0
            _local_circuit_open_until = 0.0


@contextmanager
def product_image_generation_lock(product_id: str, *, timeout: int = 900, cancel_check=None) -> Iterator[None]:
    """Serialize filesystem/checkpoint work for slots belonging to the same product."""

    token = uuid.uuid4().hex
    key = f"crawler:image-product:{product_id}"
    deadline = time.monotonic() + timeout
    client = None
    try:
        from redis import Redis

        client = Redis.from_url(
            get_settings().redis_url, socket_connect_timeout=0.4, socket_timeout=0.4,
            decode_responses=True,
        )
        while not client.set(key, token, nx=True, ex=timeout + 60):
            if cancel_check and cancel_check():
                raise ImageGenerationCancelled("图片任务已取消")
            if time.monotonic() >= deadline:
                raise VisionRateLimited("Product image slots are busy", retry_after=5)
            time.sleep(1)
    except (VisionRateLimited, ImageGenerationCancelled):
        raise
    except Exception:
        with _local_lock:
            gate = _local_product_gates.setdefault(product_id, threading.Lock())
        while not gate.acquire(timeout=1):
            if cancel_check and cancel_check():
                raise ImageGenerationCancelled("图片任务已取消")
            if time.monotonic() >= deadline:
                raise VisionRateLimited("Local product image slots are busy", retry_after=5)
        try:
            yield
        finally:
            gate.release()
        return
    try:
        yield
    finally:
        if client is not None:
            try:
                client.eval(
                    "if redis.call('get', KEYS[1]) == ARGV[1] then return redis.call('del', KEYS[1]) else return 0 end",
                    1, key, token,
                )
            except Exception:
                pass


@contextmanager
def image_request_slot(*, timeout: int = 300, cancel_check=None) -> Iterator[None]:
    with ExitStack() as slots:
        with diagnostic_phase(logger, "image_slot_wait", timeout_seconds=timeout + 60):
            slots.enter_context(_image_request_slot(timeout=timeout, cancel_check=cancel_check))
        yield


@contextmanager
def _image_request_slot(*, timeout: int = 300, cancel_check=None) -> Iterator[None]:
    if cancel_check and cancel_check():
        raise ImageGenerationCancelled("图片任务已取消")
    if image_service_circuit_open():
        raise VisionRateLimited("Image service circuit is open", retry_after=10)
    settings = get_settings()
    concurrency = settings.image_generation_concurrency
    lease_seconds = timeout + 60
    deadline = time.monotonic() + lease_seconds
    token = uuid.uuid4().hex
    key = ""
    client = None
    try:
        from redis import Redis

        client = Redis.from_url(
            settings.redis_url, socket_connect_timeout=0.4, socket_timeout=0.4,
            decode_responses=True,
        )
        while not key:
            if cancel_check and cancel_check():
                raise ImageGenerationCancelled("图片任务已取消")
            for index in range(concurrency):
                candidate = f"crawler:image-slot:{index}"
                if client.set(candidate, token, nx=True, ex=lease_seconds):
                    key = candidate
                    break
            if not key:
                if time.monotonic() >= deadline:
                    raise VisionRateLimited("Image request slots are busy", retry_after=5)
                time.sleep(1)
    except (VisionRateLimited, ImageGenerationCancelled):
        raise
    except Exception:
        # Redis outages still retain a process-local limit.
        with _local_lock:
            gate = _local_gates.setdefault(concurrency, threading.BoundedSemaphore(concurrency))
        while not gate.acquire(timeout=1):
            if cancel_check and cancel_check():
                raise ImageGenerationCancelled("图片任务已取消")
            if time.monotonic() >= deadline:
                raise VisionRateLimited("Local image request slots are busy", retry_after=5)
        try:
            yield
        finally:
            gate.release()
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
