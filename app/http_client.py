"""提供有限重试且不会泄露凭证的 HTTP 请求适配器。"""

from __future__ import annotations

import json
import mimetypes
import time
import uuid
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/152.0.0.0 Safari/537.36"


class HttpRequestError(RuntimeError):
    """不包含凭证的结构化上游错误，供任务层判断是否可恢复。"""

    def __init__(self, message: str, *, status_code: int | None = None, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.retry_after = retry_after


def http_json(
    url: str,
    *,
    payload: dict[str, Any] | None = None,
    api_key: str = "",
    timeout: int = 60,
    retries: int = 2,
) -> dict[str, Any]:
    """发送 JSON 请求，并对瞬时 HTTP 或连接故障进行有限重试。"""

    headers = {"Accept": "application/json", "User-Agent": USER_AGENT}
    body = None
    method = "GET"
    if payload is not None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"
        method = "POST"
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    for attempt in range(retries + 1):
        try:
            with urlopen(Request(url, data=body, headers=headers, method=method), timeout=timeout) as response:
                return json.loads(response.read().decode("utf-8"))
        except HTTPError as error:
            excerpt = error.read().decode("utf-8", errors="replace")[:1200]
            if (error.code == 429 or 500 <= error.code < 600) and attempt < retries:
                retry_after = error.headers.get("Retry-After", "")
                try:
                    # 限流通常需要比普通 5xx 更长的冷却时间，并优先遵守服务端建议。
                    delay = min(float(retry_after), 60.0) if retry_after else min(5 * (2 ** attempt), 60)
                except ValueError:
                    delay = min(5 * (2 ** attempt), 60)
                time.sleep(delay)
                continue
            retry_after_value = error.headers.get("Retry-After", "")
            try:
                parsed_retry_after = float(retry_after_value) if retry_after_value else None
            except ValueError:
                parsed_retry_after = None
            raise HttpRequestError(
                f"HTTP {error.code} after {attempt + 1} attempt(s): {excerpt}",
                status_code=error.code, retry_after=parsed_retry_after,
            ) from error
        except (URLError, TimeoutError, ConnectionResetError, OSError) as error:
            if attempt < retries:
                time.sleep(min(2 ** (attempt + 1), 10))
                continue
            reason = getattr(error, "reason", str(error))
            raise HttpRequestError(f"Cannot access {url} after {attempt + 1} attempt(s): {reason}") from error
    raise HttpRequestError(f"Cannot access {url}")


def http_multipart_json(
    url: str,
    *,
    fields: dict[str, str],
    files: list[tuple[str, Path]],
    api_key: str,
    timeout: int = 600,
    retries: int = 2,
) -> dict[str, Any]:
    """上传 Multipart 字段和文件，错误信息中不记录鉴权值。"""

    boundary = f"----crawler-{uuid.uuid4().hex}"
    body = bytearray()
    for name, value in fields.items():
        body.extend(f"--{boundary}\r\n".encode("ascii"))
        body.extend(f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode("ascii"))
        body.extend(str(value).encode("utf-8"))
        body.extend(b"\r\n")
    for index, (name, path) in enumerate(files, 1):
        mime = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        suffix = path.suffix.lower() or ".bin"
        body.extend(f"--{boundary}\r\n".encode("ascii"))
        body.extend(f'Content-Disposition: form-data; name="{name}"; filename="image_{index}{suffix}"\r\n'.encode("ascii"))
        body.extend(f"Content-Type: {mime}\r\n\r\n".encode("ascii"))
        body.extend(path.read_bytes())
        body.extend(b"\r\n")
    body.extend(f"--{boundary}--\r\n".encode("ascii"))
    headers = {
        "Accept": "application/json",
        "Authorization": f"Bearer {api_key}",
        "Content-Type": f"multipart/form-data; boundary={boundary}",
        "User-Agent": USER_AGENT,
    }
    for attempt in range(retries + 1):
        try:
            request = Request(url, data=bytes(body), headers=headers, method="POST")
            with urlopen(request, timeout=timeout) as response:
                return json.loads(response.read().decode("utf-8"))
        except HTTPError as error:
            excerpt = error.read().decode("utf-8", errors="replace")[:1200]
            if (error.code == 429 or 500 <= error.code < 600) and attempt < retries:
                time.sleep(min(2 ** (attempt + 1), 10))
                continue
            retry_after_value = error.headers.get("Retry-After", "")
            try:
                parsed_retry_after = float(retry_after_value) if retry_after_value else None
            except ValueError:
                parsed_retry_after = None
            raise HttpRequestError(
                f"HTTP {error.code} after {attempt + 1} attempt(s): {excerpt}",
                status_code=error.code, retry_after=parsed_retry_after,
            ) from error
        except (URLError, TimeoutError, ConnectionResetError, OSError) as error:
            if attempt < retries:
                time.sleep(min(2 ** (attempt + 1), 10))
                continue
            reason = getattr(error, "reason", str(error))
            raise HttpRequestError(f"Cannot access {url} after {attempt + 1} attempt(s): {reason}") from error
    raise HttpRequestError(f"Cannot access {url}")
