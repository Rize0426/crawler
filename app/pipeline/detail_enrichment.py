"""按最终排名补全唯一 Top1 商品详情。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from app.io_utils import save_json
from app.pipeline.detail_budget import DetailNavigationBudget
from app.pipeline.search import canonical_key
from app.product_sources import ProductDetailRequest, ProductSourceKind, default_adapters
from app.product_sources.amazon.cli import run_browser_collection

def enrich_top1_details(
    candidate: dict[str, Any],
    *,
    source: ProductSourceKind | str,
    output_dir: Path,
    queries: list[str] | None = None,
    headed: bool = False,
    adapter: Any | None = None,
) -> tuple[dict[str, Any], dict[str, Any] | None, dict[str, Any], str | None]:
    """只补全最终 Top1，并返回源审计、任务预算审计与可报告错误。"""

    source = ProductSourceKind(source)
    budget = DetailNavigationBudget(limit=1)
    planned = budget.plan([candidate])
    if not planned:
        return dict(candidate), None, budget.audit(), None

    try:
        if source == ProductSourceKind.AMAZON:
            detail_input = output_dir / "top1_detail_input.json"
            save_json(detail_input, planned)
            enriched, detail_audit = run_browser_collection(
                output_dir, queries or [], products_in=detail_input,
                details=1, pages=1, headed=headed,
            )
        else:
            adapter = adapter or default_adapters()[source]
            result = adapter.enrich_details(ProductDetailRequest(
                records=tuple(planned), output_dir=output_dir, limit=1, headed=headed,
            ))
            enriched, detail_audit = result.records, result.audit
        budget.finish(planned, detail_audit)
    except Exception as error:
        # 派发后发生的不确定失败保留预算占用，本任务不再启动第二次浏览器重试。
        return dict(candidate), None, budget.audit(), f"{type(error).__name__}: {str(error)[:1100]}"

    selected_key = canonical_key(candidate)
    enriched_top = next(
        (item for item in enriched if canonical_key(item) == selected_key),
        enriched[0] if enriched else candidate,
    )
    return dict(enriched_top), detail_audit, budget.audit(), None
