"""Coordinate Amazon search attempts across workers sharing an outbound address."""

from __future__ import annotations

import os

from app.settings import get_settings

COOLDOWN_KEY = "crawler:amazon-search:cooldown"
LOCK_KEY = "crawler:amazon-search:lock"


class AmazonSearchGuard:
    def __init__(self) -> None:
        self.client = None
        self.lock = None
        self.stop_reason = ""
        self.cooldown_seconds = 0
        self.status = "active"

    def __enter__(self) -> AmazonSearchGuard:
        try:
            from redis import Redis

            self.client = Redis.from_url(
                get_settings().redis_url, socket_connect_timeout=0.4,
                socket_timeout=0.4, decode_responses=True,
            )
            self.lock = self.client.lock(LOCK_KEY, timeout=240, blocking_timeout=180)
            if not self.lock.acquire():
                self.stop_reason = "browser_search_busy"
                return self
            self.cooldown_seconds = max(0, self.client.ttl(COOLDOWN_KEY))
            if self.cooldown_seconds:
                self.stop_reason = "risk_cooldown_active"
        except Exception:
            self.status = "unavailable"
            self.stop_reason = "risk_guard_unavailable"
            if self.lock is not None:
                try:
                    self.lock.release()
                except Exception:
                    pass
            self.lock = None
            self.client = None
        return self

    def record(self, audit: dict) -> None:
        pages = audit.get("page_audits") or []
        status = next((page.get("http_status") for page in reversed(pages) if page.get("http_status")), None)
        if audit.get("stop_reason") != "access_gate" and status not in (429, 503):
            return
        try:
            seconds = max(60, int(os.getenv("AMAZON_RISK_COOLDOWN_SECONDS", "900")))
        except ValueError:
            seconds = 900
        audit["recommended_cooldown_seconds"] = seconds
        if self.client is not None:
            try:
                if self.client.ttl(COOLDOWN_KEY) < seconds:
                    self.client.set(COOLDOWN_KEY, "1", ex=seconds)
                audit["risk_guard"] = "cooldown_set"
            except Exception:
                audit["risk_guard"] = "unavailable"

    def __exit__(self, _type, _value, _traceback) -> None:
        if self.lock is not None:
            try:
                self.lock.release()
            except Exception:
                pass
