"""Receive standard Images API delivery without forwarding gateway credentials."""

from __future__ import annotations

import base64
import ipaddress
import logging
import socket
import time
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from app.diagnostics import diagnostic_event
from app.generation.rate_limit import ImageGenerationCancelled

MAX_IMAGE_DELIVERY_BYTES = 32 * 1024 * 1024
FAKE_IP_NETWORK = ipaddress.ip_network("198.18.0.0/15")
logger = logging.getLogger(__name__)


class ImageDeliveryError(ValueError):
    pass


def _public_image_url(url: str, *, fake_ip_hosts: tuple[str, ...] = ()) -> str:
    try:
        address = urlsplit(url)
        if (address.scheme != "https" or not address.hostname or address.username
                or address.password or address.port not in (None, 443)):
            raise ValueError
    except ValueError:
        raise ImageDeliveryError("生图服务返回的图片 URL 无效或不允许访问") from None
    hostname = address.hostname.lower().rstrip(".")
    trusted_hosts = {host.strip().lower().rstrip(".") for host in fake_ip_hosts if host.strip()}
    try:
        ipaddress.ip_address(hostname)
        is_hostname = False
    except ValueError:
        is_hostname = True
    allow_fake_ip = is_hostname and hostname in trusted_hosts
    try:
        addresses = socket.getaddrinfo(address.hostname, 443, type=socket.SOCK_STREAM)
    except OSError:
        raise ImageDeliveryError("生图图片域名解析失败，请检查 DNS 后重试下载已生成图片") from None
    if not addresses:
        raise ImageDeliveryError("生图图片域名没有可用地址")
    for item in addresses:
        resolved = ipaddress.ip_address(item[4][0])
        if resolved.is_global:
            continue
        if allow_fake_ip and resolved in FAKE_IP_NETWORK:
            continue
        if resolved in FAKE_IP_NETWORK:
            raise ImageDeliveryError(
                "生图图片域名解析到代理 Fake-IP 地址；"
                "请将可信图片域名加入 IMAGE_DELIVERY_FAKE_IP_HOSTS 后重试下载已生成图片"
            )
        raise ImageDeliveryError("生图图片域名解析到非公网地址，不允许访问")
    return url


class _ImageRedirects(HTTPRedirectHandler):
    def __init__(self, fake_ip_hosts: tuple[str, ...] = ()):
        super().__init__()
        self.fake_ip_hosts = fake_ip_hosts

    def redirect_request(self, request, fp, code, message, headers, newurl):
        return super().redirect_request(
            request, fp, code, message, headers,
            _public_image_url(newurl, fake_ip_hosts=self.fake_ip_hosts),
        )


def download_generated_image(url: str, *, cancel_check=None,
                             fake_ip_hosts: tuple[str, ...] = (), timeout_seconds: int = 180) -> str:
    """Bound transfer size/time; errors never include signed URLs or auth values."""
    timeout_seconds = max(15, min(int(timeout_seconds), 300))
    started = time.monotonic()
    deadline = started + timeout_seconds
    size = 0
    diagnostic_event(logger, "image_delivery_download_started", timeout_seconds=timeout_seconds)
    try:
        request = Request(_public_image_url(url, fake_ip_hosts=fake_ip_hosts), headers={"Accept": "image/*"})
        opener = build_opener(_ImageRedirects(fake_ip_hosts))
        chunks = []
        with opener.open(request, timeout=15) as response:
            content_type = response.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
            if content_type and not (content_type.startswith("image/") or content_type == "application/octet-stream"):
                raise ImageDeliveryError("生图图片 URL 返回了非图片内容")
            while True:
                if cancel_check and cancel_check():
                    raise ImageGenerationCancelled("图片任务已取消")
                if time.monotonic() >= deadline:
                    raise ImageDeliveryError(
                        f"生图图片下载超出 {timeout_seconds} 秒预算，可重试下载已生成图片"
                    )
                chunk = response.read1(64 * 1024)
                if not chunk:
                    break
                size += len(chunk)
                if size > MAX_IMAGE_DELIVERY_BYTES:
                    raise ImageDeliveryError("生图图片超过 32 MiB 接收限制")
                chunks.append(chunk)
        if not size:
            raise ImageDeliveryError("生图图片 URL 返回空文件")
        return base64.b64encode(b"".join(chunks)).decode("ascii")
    except (ImageDeliveryError, ImageGenerationCancelled):
        raise
    except Exception as error:
        raise ImageDeliveryError(
            f"已收到生图图片 URL，但下载失败（{type(error).__name__}）；重试将优先下载已生成图片"
        ) from None
    finally:
        diagnostic_event(logger, "image_delivery_download_finished", download_bytes=size,
                         elapsed_seconds=round(time.monotonic() - started, 3))
