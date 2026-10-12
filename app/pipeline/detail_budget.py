"""商品详情页导航预算。"""

from __future__ import annotations

from typing import Any

from app.pipeline.search import canonical_key
from app.product_sources.contracts import MAX_DETAIL_ENRICHMENT_COUNT

class DetailNavigationBudget:
    """在单次任务内限制详情页导航，并阻止同一候选被立即重复派发。"""

    def __init__(self, limit: int = MAX_DETAIL_ENRICHMENT_COUNT) -> None:
        self.limit = max(0, min(int(limit), MAX_DETAIL_ENRICHMENT_COUNT))
        self.requested_count = 0
        self.planned_count = 0
        self.attempted_count = 0
        self.succeeded_count = 0
        self.attempted_ids: set[str] = set()
        self.dispatched_ids: set[str] = set()
        self._charged_count = 0

    @property
    def remaining(self) -> int:
        """返回仍可安全派发的详情导航数量。"""

        return max(self.limit - self._charged_count, 0)

    def plan(self, records: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """按输入顺序选择未派发、未尝试且仍在预算内的候选。"""

        self.requested_count += len(records)
        available = self.remaining
        if available <= 0:
            return []
        planned: list[dict[str, Any]] = []
        seen: set[str] = set()
        for record in records:
            identifier = canonical_key(record)
            status = str(record.get("detail_status") or "not_attempted")
            if (
                not identifier
                or identifier in seen
                or identifier in self.dispatched_ids
                or status != "not_attempted"
            ):
                continue
            seen.add(identifier)
            planned.append(record)
            if len(planned) >= available:
                break

        identifiers = {canonical_key(record) for record in planned}
        self.dispatched_ids.update(identifier for identifier in identifiers if identifier)
        self.planned_count += len(planned)
        # 派发时先占用预算；只有审计明确确认未导航的数量才会归还。
        self._charged_count += len(planned)
        return planned

    def finish(self, planned: list[dict[str, Any]], audit: dict[str, Any]) -> None:
        """按采集器审计登记本轮真实尝试/成功数，并释放未使用预算。"""

        attempted = self._audit_count(audit, "detail_attempted")
        succeeded = self._audit_count(audit, "detail_succeeded")
        attempted = min(attempted, len(planned), self.limit - self.attempted_count)
        succeeded = min(succeeded, attempted)
        self.attempted_count += attempted
        self.succeeded_count += succeeded
        self._charged_count -= len(planned) - attempted

        audit_ids = [
            canonical_key({"id": item.get("id") or item.get("asin")})
            for item in audit.get("detail_audits", [])
            if isinstance(item, dict) and (item.get("id") or item.get("asin"))
        ]
        if len(audit_ids) < attempted:
            audit_ids.extend(
                canonical_key(record)
                for record in planned
                if record.get("url") and canonical_key(record) not in audit_ids
            )
        self.attempted_ids.update(identifier for identifier in audit_ids[:attempted] if identifier)

    def audit(self) -> dict[str, Any]:
        """输出任务级汇总；requested/planned/attempted/succeeded 保持各自语义。"""

        return {
            "detail_limit": self.limit,
            "detail_requested": self.requested_count,
            "detail_requested_count": self.requested_count,
            "detail_planned": self.planned_count,
            "detail_planned_count": self.planned_count,
            "detail_attempted": self.attempted_count,
            "detail_attempted_count": self.attempted_count,
            "detail_succeeded": self.succeeded_count,
            "detail_succeeded_count": self.succeeded_count,
            "detail_skipped_count": self.planned_count - self.attempted_count,
            "detail_remaining_budget": self.remaining,
            "attempted_ids": sorted(self.attempted_ids),
            "dispatched_ids": sorted(self.dispatched_ids),
        }

    @staticmethod
    def _audit_count(audit: dict[str, Any], field: str) -> int:
        value = audit.get(field, audit.get(f"{field}_count", 0))
        try:
            return max(int(value), 0)
        except (TypeError, ValueError):
            return 0
