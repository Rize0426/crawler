"""规则中心模块的离线回归测试，不访问真实平台页面。"""

from __future__ import annotations

from dataclasses import dataclass

from app.rule_center.cli import RuleCenterRunner
from app.rule_center.database import DatabaseManager
from app.rule_center.diff_utils import calculate_diff
from app.rule_center.scraper import (
    PlatformConfig,
    RuleIndexItem,
    RuleProbe,
    RuleSnapshot,
    _date_like,
)


def _snapshot(platform: str, slug: str, text: str, updated: str = "2026-01-01") -> RuleSnapshot:
    """构造测试用正文快照。"""

    from app.rule_center.scraper import _sha256

    return RuleSnapshot(
        platform=platform,
        rule_slug=slug,
        title="测试规则",
        category_path=("一级", "二级"),
        url=f"https://example.test/{slug}",
        version_date=updated,
        content_text=text,
        content_html=f"<p>{text}</p>",
        content_hash=_sha256(text),
        scraped_at="2026-01-02T00:00:00+00:00",
        source_updated_at=updated,
    )


def test_database_keeps_history_and_isolates_platforms() -> None:
    """同哈希跳过、变化生成新版本且不同平台不串数据。"""

    db = DatabaseManager(":memory:")
    first = db.upsert_rule("platform-a", ["A", "B"], "same-slug", "A", "https://a.test/r")
    second = db.upsert_rule("platform-b", ["A", "B"], "same-slug", "B", "https://b.test/r")
    assert first != second

    assert db.save_version(
        first,
        content_text="第一条\n\n原文",
        content_html="<p>第一条</p><p>原文</p>",
        effective_date="2026-01-03",
    ).version_number == 1
    assert db.save_version(first, content_text="第一条\n\n原文").changed is False
    changed = db.save_version(first, content_text="第一条\n\n新文")
    assert changed.version_number == 2
    versions = db.get_rule_versions(first)
    assert len(versions) == 2
    assert versions[1]["content_html"] == "<p>第一条</p><p>原文</p>"
    assert versions[1]["effective_date"] == "2026-01-03"
    assert versions[0]["is_latest"] == 1
    assert versions[1]["is_latest"] == 0
    assert len(db.get_changelogs(first)) == 1
    assert db.get_rule_by_slug("same-slug", "platform-b")["id"] == second


def test_diff_ignores_html_script_and_reports_clause_change() -> None:
    """HTML 中的脚本噪声不应进入条款差异。"""

    result = calculate_diff(
        "<p>第一条</p><script>old_noise()</script><p>原文</p>",
        "<p>第一条</p><script>new_noise()</script><p>新文</p>",
    )
    assert result.has_changes
    assert "原文" in result.summary
    assert "new_noise" not in result.summary


def test_date_probe_keeps_timestamp_precision() -> None:
    """同一天内的不同更新时间也必须能触发增量检查。"""

    assert _date_like("2026-01-01T10:15:30+08:00") == "2026-01-01T10:15:30+08:00"


@dataclass
class _FakeScraper:
    """只实现 Runner 用到的接口，验证增量跳过策略。"""

    config: PlatformConfig
    item: RuleIndexItem
    snapshot: RuleSnapshot
    scrape_calls: int = 0
    probe_calls: int = 0

    def crawl_catalog(self) -> list[RuleIndexItem]:
        return [self.item]

    def scrape_rule(self, item: RuleIndexItem) -> RuleSnapshot:
        self.scrape_calls += 1
        return self.snapshot

    def probe_rule(self, item: RuleIndexItem) -> RuleProbe:
        self.probe_calls += 1
        return RuleProbe(self.snapshot.source_updated_at, self.snapshot.content_hash, self.snapshot)


def test_runner_skips_when_catalog_timestamp_is_unchanged() -> None:
    """目录更新时间未变化时，正文抓取器不应被调用。"""

    config = PlatformConfig(platform="test-platform", start_url="https://example.test")
    item = RuleIndexItem(config.platform, "rule-r-1", "测试规则", ("政策",), "https://example.test/rule-r-1", "2026-01-01")
    snapshot = _snapshot(config.platform, item.rule_slug, "第一条\n\n原文")
    scraper = _FakeScraper(config, item, snapshot)
    db = DatabaseManager(":memory:")
    runner = RuleCenterRunner(scraper, db)
    runner.initialize()
    assert scraper.scrape_calls == 1

    runner.check_updates()
    assert scraper.scrape_calls == 1
    assert scraper.probe_calls == 0
    assert len(db.get_rule_versions(1)) == 1
