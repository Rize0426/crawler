"""Correlated timing events without request bodies, credentials or response contents."""

from __future__ import annotations

import json
import logging
import time
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import urlsplit, urlunsplit
from uuid import uuid4

from app.io_utils import save_json

_context: ContextVar[dict[str, Any]] = ContextVar("diagnostic_context", default={})
_trace_path: ContextVar[Path | None] = ContextVar("diagnostic_trace_path", default=None)


def diagnostic_request_url(url: str) -> str:
    """Expose scheme, host, port and route without credentials or query secrets."""

    address = urlsplit(url)
    host = address.hostname or ""
    if ":" in host:
        host = f"[{host}]"
    if address.port is not None:
        host += f":{address.port}"
    return urlunsplit((address.scheme, host, address.path, "", ""))


def save_diagnostic_artifact(name: str, data: Any) -> str | None:
    """Keep failed response data beside the task trace, never in shared logs."""

    trace = _trace_path.get()
    if trace is None:
        return None
    path = trace.parent / f"{name}-{uuid4().hex}.json"
    try:
        save_json(path, data)
    except OSError as error:
        logging.getLogger(__name__).warning("Cannot persist diagnostic artifact: %s", type(error).__name__)
        return None
    return path.name


@contextmanager
def diagnostic_context(*, trace_path: Path | None = None, **fields: Any) -> Iterator[None]:
    token = _context.set({**_context.get(), **fields})
    path_token = _trace_path.set(trace_path or _trace_path.get())
    try:
        yield
    finally:
        _trace_path.reset(path_token)
        _context.reset(token)


def diagnostic_event(logger: logging.Logger, event: str, **fields: Any) -> None:
    record = {
        **_context.get(), **fields, "event": event,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }
    line = json.dumps(record, ensure_ascii=False, default=str)
    logger.info("diagnostic %s", line)
    path = _trace_path.get()
    if path is not None:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as stream:
                stream.write(line + "\n")
        except OSError as error:
            logger.warning("Cannot persist diagnostic event: %s", type(error).__name__)


@contextmanager
def diagnostic_phase(logger: logging.Logger, phase: str, **fields: Any) -> Iterator[dict[str, Any]]:
    details = dict(fields)
    started = time.monotonic()
    diagnostic_event(logger, "phase_started", phase=phase, **details)
    try:
        yield details
    except BaseException as error:
        details.update({
            "outcome": "failed", "error_type": type(error).__name__,
        })
        status_code = getattr(error, "status_code", None) or getattr(error, "code", None)
        if isinstance(status_code, int):
            details["status_code"] = status_code
        raise
    else:
        details["outcome"] = "succeeded"
    finally:
        details["elapsed_seconds"] = round(time.monotonic() - started, 3)
        diagnostic_event(logger, "phase_finished", phase=phase, **details)
