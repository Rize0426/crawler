"""Amazon 浏览器采集子进程入口与审计读取。"""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
from typing import Any

from app.paths import ROOT
from app.product_sources.amazon.risk_guard import AmazonSearchGuard
from app.product_sources.contracts import (
    BROWSER_SEARCH_PAGES_PER_QUERY,
    BROWSER_SEARCH_QUERY_LIMIT,
    MAX_DETAIL_ENRICHMENT_COUNT,
)

def run_browser_collection(
    output_dir: Path,
    queries: list[str],
    *,
    products_in: Path | None = None,
    details: int = 0,
    pages: int = 1,
    headed: bool = False,
    eligibility: dict[str, Any] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """以子进程运行本机浏览器采集器，并读取商品和审计结果。"""

    queries = list(dict.fromkeys(query.strip() for query in queries if query.strip()))[:BROWSER_SEARCH_QUERY_LIMIT]
    pages = min(max(pages, 1), BROWSER_SEARCH_PAGES_PER_QUERY)
    details = min(max(details, 0), MAX_DETAIL_ENRICHMENT_COUNT)
    suffix = "details" if products_in else "search"
    products_path = output_dir / f"browser_{suffix}_products.json"
    issues_path = output_dir / f"browser_{suffix}_audit.json"
    command = [
        sys.executable,
        "-m",
        "app.product_sources.amazon.collector",
        "--out", str(products_path),
        "--issues", str(issues_path),
        "--pages", str(pages),
        "--details", str(details),
    ]
    for query in queries:
        command.extend(["--query", query])
    if products_in:
        command.extend(["--products-in", str(products_in)])
    if headed:
        command.append("--headed")
    if eligibility is not None and products_in is None:
        from app.io_utils import save_json

        eligibility_path = output_dir / "browser_search_eligibility.json"
        save_json(eligibility_path, eligibility)
        command.extend(["--eligibility-in", str(eligibility_path)])
    # Only checkpoints from this invocation may be recovered after a child timeout.
    products_path.unlink(missing_ok=True)
    issues_path.unlink(missing_ok=True)
    def run() -> dict[str, Any]:
        try:
            # Up to 60s for browser cold starts, then the existing search/detail work budget.
            completed = subprocess.run(command, cwd=ROOT, capture_output=True, text=True, timeout=180 if products_in is None else 150)
            audit: dict[str, Any] = {
                "returncode": completed.returncode,
                "stdout": completed.stdout[-3000:],
                "stderr": completed.stderr[-3000:],
            }
        except subprocess.TimeoutExpired:
            audit = {"returncode": -1, "subprocess_timeout": True}
        if issues_path.exists():
            audit.update(json.loads(issues_path.read_text(encoding="utf-8-sig")))
        if audit.get("subprocess_timeout"):
            audit["stop_reason"] = "subprocess_time_budget_reached"
        return audit

    if products_in is None:
        with AmazonSearchGuard() as guard:
            if guard.stop_reason:
                return [], {
                    "returncode": 1, "stop_reason": guard.stop_reason,
                    "attempted_page_count": 0, "page_audits": [],
                    "cooldown_seconds": guard.cooldown_seconds,
                }
            audit = run()
            audit["risk_guard"] = guard.status
            guard.record(audit)
    else:
        audit = run()
    records = json.loads(products_path.read_text(encoding="utf-8-sig")) if products_path.exists() else []
    return records, audit
