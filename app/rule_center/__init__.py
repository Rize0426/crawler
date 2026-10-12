"""规则抓取、版本存储和差异巡检的独立功能边界。"""

from app.rule_center.cli import RuleCenterRunner, RunStats
from app.rule_center.database import DatabaseManager, VersionWriteResult
from app.rule_center.diff_utils import DiffResult, calculate_diff
from app.rule_center.scraper import PlatformConfig, RuleIndexItem, RuleProbe, RuleScraper, RuleSnapshot

__all__ = [
    "DatabaseManager",
    "DiffResult",
    "PlatformConfig",
    "RuleCenterRunner",
    "RuleIndexItem",
    "RuleProbe",
    "RuleScraper",
    "RuleSnapshot",
    "RunStats",
    "VersionWriteResult",
    "calculate_diff",
]
