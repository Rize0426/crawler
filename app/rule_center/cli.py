"""规则中心抓取命令行入口。

示例：

``python -m app.rule_center --init --platform voghion``
``python -m app.rule_center --check-update --platform another-platform --start-url https://...``

平台配置、数据库位置和抓取参数均可通过参数或 JSON 配置文件替换，数据库中
始终以 ``platform`` 字段隔离不同来源，旧版本正文不会被更新覆盖。
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass, asdict
import json
import logging
from pathlib import Path
import sys
from typing import Any, Iterable, Mapping

from app.rule_center.database import DEFAULT_DATABASE_PATH, DatabaseManager
from app.rule_center.scraper import (
    DEFAULT_PLATFORM,
    DEFAULT_START_URL,
    PlatformConfig,
    RuleIndexItem,
    RuleScraper,
    RuleSnapshot,
)


LOGGER = logging.getLogger("rule_center")


@dataclass
class RunStats:
    """一次初始化或巡检的统计结果。"""

    mode: str
    platform: str
    catalog_count: int = 0
    new_count: int = 0
    changed_count: int = 0
    skipped_count: int = 0
    error_count: int = 0

    def to_dict(self) -> dict[str, Any]:
        """转成可序列化的统计字典。"""

        return asdict(self)


def _load_platform_config(path: str | None, platform: str | None) -> Mapping[str, Any]:
    """读取平台 JSON 配置；支持单平台对象和 ``platforms`` 映射两种格式。"""

    if not path:
        return {}
    config_path = Path(path)
    data = json.loads(config_path.read_text(encoding="utf-8-sig"))
    if not isinstance(data, dict):
        raise ValueError("平台配置文件必须是 JSON 对象")
    platforms = data.get("platforms")
    if isinstance(platforms, dict):
        selected = platform or data.get("default_platform")
        if selected and isinstance(platforms.get(selected), dict):
            return platforms[selected]
        if len(platforms) == 1:
            only = next(iter(platforms.values()))
            return only if isinstance(only, dict) else {}
        raise ValueError("平台配置包含多个平台，请通过 --platform 指定")
    return data


def build_config(args: argparse.Namespace) -> PlatformConfig:
    """合并 JSON 配置和 CLI 覆盖项，生成平台配置。"""

    raw = dict(_load_platform_config(args.config, args.platform))
    if args.platform is not None:
        raw["platform"] = args.platform
    if args.start_url is not None:
        raw["start_url"] = args.start_url
    if args.rule_pattern is not None:
        raw["rule_url_pattern"] = args.rule_pattern
    return PlatformConfig.from_mapping(raw)


def _log_snapshot_error(item: RuleIndexItem, error: Exception) -> None:
    """统一输出单规则失败信息，巡检继续处理其他规则。"""

    LOGGER.exception("[ERROR] 《%s》抓取失败 (%s): %s", item.title, item.url, error)


class RuleCenterRunner:
    """把通用抓取器与 SQLite 版本仓库编排在一起。"""

    def __init__(self, scraper: RuleScraper, database: DatabaseManager) -> None:
        self.scraper = scraper
        self.database = database
        self.platform = scraper.config.platform

    @staticmethod
    def _category_path(item: RuleIndexItem | RuleSnapshot) -> list[str]:
        """把 dataclass 中的分类元组转换为数据库可接受的列表。"""

        return [str(value).strip() for value in item.category_path if str(value).strip()]

    def _save_snapshot(
        self,
        item: RuleIndexItem,
        snapshot: RuleSnapshot,
        *,
        is_new: bool,
    ) -> bool:
        """写入规则元数据和版本快照，并打印新增/更新日志。"""

        rule_id = self.database.upsert_rule(
            platform=self.platform,
            category_path=self._category_path(snapshot),
            rule_slug=snapshot.rule_slug,
            title=snapshot.title or item.title,
            url=snapshot.url or item.url,
        )
        result = self.database.save_version(
            rule_id,
            content_text=snapshot.content_text,
            content_html=snapshot.content_html,
            content_hash=snapshot.content_hash,
            version_date=snapshot.version_date,
            source_updated_at=snapshot.source_updated_at or item.updated_at,
            effective_date=snapshot.effective_date,
            scraped_at=snapshot.scraped_at,
        )
        if not result.changed:
            LOGGER.info("[SKIP] 《%s》内容无变化，已跳过", item.title)
            return False
        if is_new or result.version_number == 1:
            LOGGER.info("[NEW] 《%s》已保存初始版本 v1", item.title)
        else:
            LOGGER.info(
                "[NEW VERSION] 《%s》检测到条款更新，已保存 v%s 并生成 Diff",
                item.title,
                result.version_number,
            )
        if result.diff_summary:
            LOGGER.info("[DIFF] 《%s》\n%s", item.title, result.diff_summary)
        return True

    def _select_catalog(
        self,
        *,
        only_url: str | None = None,
        limit: int | None = None,
    ) -> list[RuleIndexItem]:
        """按需选择完整目录或单条明确规则 URL。"""

        catalog = (
            [self.scraper.build_rule_item(only_url)]
            if only_url
            else self.scraper.crawl_catalog()
        )
        if limit is not None:
            return catalog[: max(0, limit)]
        return catalog

    def initialize(
        self,
        *,
        limit: int | None = None,
        only_url: str | None = None,
    ) -> RunStats:
        """首次全量抓取，或在指定 URL 模式下只建立一条规则基线。"""

        stats = RunStats("init", self.platform)
        catalog = self._select_catalog(only_url=only_url, limit=limit)
        stats.catalog_count = len(catalog)
        for item in catalog:
            try:
                snapshot = self.scraper.scrape_rule(item)
                saved = self._save_snapshot(item, snapshot, is_new=True)
                if saved:
                    stats.new_count += 1
                else:
                    stats.skipped_count += 1
            except Exception as error:
                stats.error_count += 1
                _log_snapshot_error(item, error)
        return stats

    def check_updates(
        self,
        *,
        limit: int | None = None,
        only_url: str | None = None,
    ) -> RunStats:
        """先比目录时间戳，再只为新增/疑似变化规则访问正文。"""

        stats = RunStats("check-update", self.platform)
        catalog = self._select_catalog(only_url=only_url, limit=limit)
        stats.catalog_count = len(catalog)
        for item in catalog:
            try:
                rule = self.database.get_rule_by_slug(item.rule_slug, self.platform)
                if rule is None:
                    snapshot = self.scraper.scrape_rule(item)
                    if self._save_snapshot(item, snapshot, is_new=True):
                        stats.new_count += 1
                    else:
                        stats.skipped_count += 1
                    continue

                latest = self.database.get_latest_version(int(rule["id"]))
                if latest is None:
                    snapshot = self.scraper.scrape_rule(item)
                    if self._save_snapshot(item, snapshot, is_new=True):
                        stats.new_count += 1
                    else:
                        stats.skipped_count += 1
                    continue

                # 目录更新时间可靠且未改变时，不请求规则正文页面。
                listing_updated = item.updated_at.strip()
                stored_updated = str(latest.get("source_updated_at") or "").strip()
                if listing_updated and stored_updated and listing_updated == stored_updated:
                    stats.skipped_count += 1
                    LOGGER.info("[SKIP] 《%s》目录更新时间未变化，已跳过正文", item.title)
                    continue

                # 无时间戳或时间戳变化时访问页面；探针结果会复用正文，避免二次请求。
                probe = self.scraper.probe_rule(item)
                latest_hash = str(latest.get("content_hash") or "")
                if probe.content_hash and probe.content_hash == latest_hash:
                    stats.skipped_count += 1
                    LOGGER.info("[SKIP] 《%s》内容无变化，已跳过", item.title)
                    continue
                snapshot = probe.snapshot or self.scraper.scrape_rule(item)
                if self._save_snapshot(item, snapshot, is_new=False):
                    stats.changed_count += 1
                else:
                    stats.skipped_count += 1
            except Exception as error:
                stats.error_count += 1
                _log_snapshot_error(item, error)
        return stats


def build_parser() -> argparse.ArgumentParser:
    """创建命令行参数解析器。"""

    parser = argparse.ArgumentParser(description="通用电商平台规则中心抓取与版本巡检")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--init", action="store_true", help="首次全量初始化")
    mode.add_argument("--check-update", action="store_true", help="增量巡检")
    parser.add_argument("--config", help="平台 JSON 配置文件路径")
    parser.add_argument("--platform", help=f"平台标识，默认 {DEFAULT_PLATFORM}")
    # argparse 会把 help 中的百分号当作旧式格式化占位符，URL 编码需转义。
    parser.add_argument(
        "--start-url",
        help="规则中心入口，默认 " + DEFAULT_START_URL.replace("%", "%%"),
    )
    parser.add_argument("--rule-pattern", help="规则 URL slug 提取正则，需包含可选 slug 命名组")
    parser.add_argument(
        "--only-url",
        help="只抓取/巡检指定规则 URL，不访问目录中的其他规则",
    )
    parser.add_argument(
        "--reset-platform",
        action="store_true",
        help="初始化前清空当前平台旧规则及版本（破坏性操作，需显式指定）",
    )
    parser.add_argument("--db-path", default=DEFAULT_DATABASE_PATH, help="SQLite 文件路径")
    parser.add_argument("--headed", action="store_true", help="显示浏览器窗口")
    parser.add_argument("--timeout-ms", type=int, default=45_000, help="单页超时毫秒")
    parser.add_argument("--retries", type=int, default=3, help="页面失败重试次数")
    parser.add_argument("--delay-seconds", type=float, default=0.8, help="请求间隔秒数")
    parser.add_argument("--limit", type=int, help="限制本次处理的目录条目数量")
    parser.add_argument("--log-level", default="INFO", choices=("DEBUG", "INFO", "WARNING", "ERROR"))
    parser.add_argument("--summary-json", help="将运行统计写入指定 JSON 文件")
    return parser


def main(argv: list[str] | None = None) -> int:
    """命令行主函数，返回适合脚本调用的退出码。"""

    parser = build_parser()
    args = parser.parse_args(argv)
    if args.reset_platform and not args.init:
        parser.error("--reset-platform 只能与 --init 一起使用")
    logging.basicConfig(
        level=getattr(logging, args.log_level),
        format="%(asctime)s %(levelname)s %(message)s",
    )
    try:
        config = build_config(args)
        with DatabaseManager(args.db_path) as database:
            if args.reset_platform:
                removed = database.reset_platform(config.platform)
                LOGGER.warning(
                    "[RESET] 已清空平台 %s 的 %s 条旧规则，准备建立新基线",
                    config.platform,
                    removed,
                )
            with RuleScraper(
                config,
                headless=not args.headed,
                timeout_ms=args.timeout_ms,
                retries=args.retries,
                delay_seconds=args.delay_seconds,
            ) as scraper:
                runner = RuleCenterRunner(scraper, database)
                stats = (
                    runner.initialize(limit=args.limit, only_url=args.only_url)
                    if args.init
                    else runner.check_updates(limit=args.limit, only_url=args.only_url)
                )
        if args.summary_json:
            summary_path = Path(args.summary_json)
            summary_path.parent.mkdir(parents=True, exist_ok=True)
            summary_path.write_text(json.dumps(stats.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
        LOGGER.info("[SUMMARY] %s", json.dumps(stats.to_dict(), ensure_ascii=False))
        return 0 if stats.error_count == 0 else 2
    except KeyboardInterrupt:
        LOGGER.error("任务被用户中断")
        return 130
    except Exception as error:
        LOGGER.exception("任务启动失败: %s", error)
        return 1


if __name__ == "__main__":
    sys.exit(main())
