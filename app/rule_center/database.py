"""通用电商规则中心的 SQLite 持久化层。

数据库模块刻意只依赖 Python 标准库，负责规则元数据、不可变版本快照以及
变更日志的事务化写入。抓取和差异计算逻辑放在其他模块，便于单独测试。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timezone
import hashlib
from pathlib import Path
import sqlite3
from typing import Any, Iterable, Iterator, Mapping, Sequence


DEFAULT_PLATFORM = "voghion"
# 默认数据库路径使用平台无关的名称；不同平台通过 rules.platform 隔离。
DEFAULT_DATABASE_PATH = "storage/rule_versions.sqlite3"


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS rules (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    platform      TEXT NOT NULL,
    category_path TEXT NOT NULL DEFAULT '',
    rule_slug     TEXT NOT NULL,
    title         TEXT NOT NULL DEFAULT '',
    url           TEXT NOT NULL,
    created_at    TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (platform, rule_slug),
    UNIQUE (platform, url)
);

CREATE TABLE IF NOT EXISTS rule_versions (
    version_id     INTEGER PRIMARY KEY AUTOINCREMENT,
    rule_id        INTEGER NOT NULL,
    version_number INTEGER NOT NULL CHECK (version_number > 0),
    version_date   TEXT,
    content_text   TEXT NOT NULL,
    content_html   TEXT NOT NULL DEFAULT '',
    content_hash   TEXT NOT NULL,
    is_latest      INTEGER NOT NULL DEFAULT 1 CHECK (is_latest IN (0, 1)),
    scraped_at     TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    source_updated_at TEXT NOT NULL DEFAULT '',
    effective_date TEXT NOT NULL DEFAULT '',
    FOREIGN KEY (rule_id) REFERENCES rules(id) ON DELETE CASCADE,
    UNIQUE (rule_id, version_number)
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_rule_versions_latest
    ON rule_versions (rule_id)
    WHERE is_latest = 1;

CREATE INDEX IF NOT EXISTS idx_rule_versions_rule
    ON rule_versions (rule_id, version_number DESC);

CREATE INDEX IF NOT EXISTS idx_rule_versions_hash
    ON rule_versions (rule_id, content_hash);

CREATE TABLE IF NOT EXISTS rule_changelog (
    change_id    INTEGER PRIMARY KEY AUTOINCREMENT,
    rule_id      INTEGER NOT NULL,
    from_version INTEGER NOT NULL,
    to_version   INTEGER NOT NULL,
    diff_summary TEXT NOT NULL DEFAULT '',
    detected_at  TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (rule_id) REFERENCES rules(id) ON DELETE CASCADE,
    UNIQUE (rule_id, from_version, to_version)
);

CREATE INDEX IF NOT EXISTS idx_rule_changelog_rule
    ON rule_changelog (rule_id, detected_at DESC);

-- 分类节点和规则关联表保留目录树信息，rules.category_path 仍保存可读面包屑。
CREATE TABLE IF NOT EXISTS category_nodes (
    category_id INTEGER PRIMARY KEY AUTOINCREMENT,
    platform TEXT NOT NULL,
    name TEXT NOT NULL,
    parent_id INTEGER,
    path TEXT NOT NULL,
    UNIQUE(platform, path),
    FOREIGN KEY(parent_id) REFERENCES category_nodes(category_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS rule_categories (
    rule_id INTEGER NOT NULL,
    category_id INTEGER NOT NULL,
    PRIMARY KEY(rule_id, category_id),
    FOREIGN KEY(rule_id) REFERENCES rules(id) ON DELETE CASCADE,
    FOREIGN KEY(category_id) REFERENCES category_nodes(category_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_category_nodes_platform ON category_nodes(platform, path);
"""


def utc_now() -> str:
    """返回无时区歧义的 UTC ISO-8601 时间字符串。"""

    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def utc_today() -> str:
    """返回 UTC 日期，作为缺失页面生效日期时的回退值。"""

    return date.today().isoformat()


def calculate_content_hash(content_text: str | None) -> str:
    """使用 UTF-8 计算正文 SHA-256 指纹。"""

    value = "" if content_text is None else str(content_text)
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


# 常见的函数名别名，便于独立脚本复用同一套指纹算法。
hash_content = calculate_content_hash
hash_text = calculate_content_hash


def normalize_category_path(category_path: str | Sequence[str] | None) -> str:
    """将列表形式的面包屑统一保存为 ``A > B > C`` 文本。"""

    if category_path is None:
        return ""
    if isinstance(category_path, str):
        return category_path.strip()
    return " > ".join(
        str(item).strip() for item in category_path if str(item).strip()
    )


@dataclass(frozen=True)
class VersionWriteResult:
    """一次版本写入或跳过操作的结果。"""

    version_id: int
    version_number: int
    changed: bool
    from_version: int | None = None
    to_version: int | None = None
    change_id: int | None = None
    diff_summary: str = ""

    @property
    def skipped(self) -> bool:
        """是否因内容未变化而跳过正文写入。"""

        return not self.changed

    def __int__(self) -> int:
        """允许旧调用方将结果当作 version_id 使用。"""

        return self.version_id


class DatabaseManager:
    """规则数据库访问对象。

    实例默认自动初始化表结构；显式调用 :meth:`initialize` 也是幂等的。
    一个实例持有一个 SQLite 连接，适合单进程命令行抓取任务使用。
    """

    def __init__(
        self,
        db_path: str | Path = DEFAULT_DATABASE_PATH,
        *,
        timeout: float = 30.0,
        auto_initialize: bool = True,
    ) -> None:
        self.db_path = str(db_path)
        if self.db_path != ":memory:":
            parent = Path(self.db_path).expanduser().resolve().parent
            parent.mkdir(parents=True, exist_ok=True)

        self._connection = sqlite3.connect(
            self.db_path,
            timeout=timeout,
            check_same_thread=False,
        )
        self._connection.row_factory = sqlite3.Row
        self._connection.execute("PRAGMA foreign_keys = ON")
        # WAL 对文件数据库能减少抓取查询与写入之间的锁竞争；内存库不支持。
        if self.db_path != ":memory:":
            try:
                self._connection.execute("PRAGMA journal_mode = WAL")
            except sqlite3.DatabaseError:
                # 某些只读或特殊文件系统不接受 WAL，默认模式仍可正常工作。
                pass
        if auto_initialize:
            self.initialize()

    @property
    def connection(self) -> sqlite3.Connection:
        """返回底层连接，供需要执行只读查询的调用方使用。"""

        if self._connection is None:
            raise RuntimeError("数据库连接已关闭")
        return self._connection

    @property
    def conn(self) -> sqlite3.Connection:
        """``connection`` 的简短别名。"""

        return self.connection

    def __enter__(self) -> "DatabaseManager":
        return self

    def __exit__(self, exc_type: Any, exc_value: Any, traceback: Any) -> None:
        self.close()

    def initialize(self) -> None:
        """创建规则表、版本表、变更表及相关索引。"""

        self.connection.executescript(SCHEMA_SQL)
        # 兼容早期版本数据库：新增列使用 ALTER TABLE，不破坏已有历史快照。
        for table, column, definition in (
            ("rule_versions", "content_html", "TEXT NOT NULL DEFAULT ''"),
            ("rule_versions", "source_updated_at", "TEXT NOT NULL DEFAULT ''"),
            ("rule_versions", "effective_date", "TEXT NOT NULL DEFAULT ''"),
        ):
            columns = {
                str(row["name"])
                for row in self.connection.execute(f"PRAGMA table_info({table})")
            }
            if column not in columns:
                self.connection.execute(
                    f"ALTER TABLE {table} ADD COLUMN {column} {definition}"
                )
        self.connection.commit()

    # 兼容命令行脚本中常见的初始化命名。
    initialize_db = initialize
    create_tables = initialize

    def close(self) -> None:
        """关闭数据库连接；重复调用不会报错。"""

        if self._connection is not None:
            self._connection.close()
            self._connection = None  # type: ignore[assignment]

    def reset_platform(self, platform: str = DEFAULT_PLATFORM) -> int:
        """显式清空一个平台的规则、版本、Diff 和分类数据。

        该操作只用于重新建立干净的全量基线，默认不会自动调用；调用方应通过
        CLI 的 ``--reset-platform`` 明确确认，避免误删其他平台或历史快照。
        返回被删除的规则数量。
        """

        platform_value = (platform or DEFAULT_PLATFORM).strip()
        with self.connection:
            count = int(
                self.connection.execute(
                    "SELECT COUNT(*) FROM rules WHERE platform = ?",
                    (platform_value,),
                ).fetchone()[0]
            )
            # 外键级联会先移除 rule_versions、rule_changelog 和 rule_categories。
            self.connection.execute(
                "DELETE FROM rules WHERE platform = ?", (platform_value,)
            )
            # 规则全部删除后，平台分类节点已无归属，避免残留旧目录树。
            self.connection.execute(
                "DELETE FROM category_nodes WHERE platform = ?", (platform_value,)
            )
        return count

    clear_platform = reset_platform

    # ------------------------------------------------------------------
    # 规则元数据
    # ------------------------------------------------------------------
    def upsert_rule(
        self,
        platform: str = DEFAULT_PLATFORM,
        category_path: str | Sequence[str] | None = None,
        rule_slug: str = "",
        title: str = "",
        url: str = "",
        created_at: str | None = None,
    ) -> int:
        """按平台和 slug 创建或更新规则元数据，返回 ``rules.id``。

        更新只修改当前页面元数据，不接触 ``rule_versions``，因此不会覆盖
        任意历史正文。若旧数据库中 slug 尚未稳定，也会尝试按 URL 找回记录。
        """

        platform_value = (platform or DEFAULT_PLATFORM).strip()
        slug_value = str(rule_slug or "").strip()
        url_value = str(url or "").strip()
        if not slug_value:
            raise ValueError("rule_slug 不能为空")
        if not url_value:
            raise ValueError("url 不能为空")

        category_value = normalize_category_path(category_path)
        title_value = str(title or "").strip()
        created_value = created_at or utc_now()
        cursor = self.connection.cursor()
        try:
            row = cursor.execute(
                "SELECT id FROM rules WHERE platform = ? AND rule_slug = ?",
                (platform_value, slug_value),
            ).fetchone()
            if row is None:
                row = cursor.execute(
                    "SELECT id FROM rules WHERE platform = ? AND url = ?",
                    (platform_value, url_value),
                ).fetchone()

            with self.connection:
                if row is None:
                    cursor.execute(
                        """
                        INSERT INTO rules
                            (platform, category_path, rule_slug, title, url, created_at)
                        VALUES (?, ?, ?, ?, ?, ?)
                        """,
                        (
                            platform_value,
                            category_value,
                            slug_value,
                            title_value,
                            url_value,
                            created_value,
                        ),
                    )
                    rule_id = int(cursor.lastrowid)
                else:
                    rule_id = int(row["id"])
                    cursor.execute(
                        """
                        UPDATE rules
                        SET platform = ?, category_path = ?, rule_slug = ?,
                            title = ?, url = ?
                        WHERE id = ?
                        """,
                        (
                            platform_value,
                            category_value,
                            slug_value,
                            title_value,
                            url_value,
                            rule_id,
                        ),
                    )

                # 将面包屑拆成层级节点，避免只有一列文本无法还原树结构。
                self._sync_categories(
                    rule_id,
                    platform_value,
                    [part.strip() for part in category_value.split(">") if part.strip()],
                )
                return rule_id
        finally:
            cursor.close()

    def _sync_categories(
        self, rule_id: int, platform: str, categories: Sequence[str]
    ) -> None:
        """把一条面包屑路径同步为分类节点和规则关联。"""

        connection = self.connection
        connection.execute("DELETE FROM rule_categories WHERE rule_id = ?", (rule_id,))
        parent_id: int | None = None
        parts: list[str] = []
        for name in categories:
            parts.append(name)
            path = " > ".join(parts)
            row = connection.execute(
                "SELECT category_id FROM category_nodes WHERE platform = ? AND path = ?",
                (platform, path),
            ).fetchone()
            if row is None:
                cursor = connection.execute(
                    """
                    INSERT INTO category_nodes(platform, name, parent_id, path)
                    VALUES (?, ?, ?, ?)
                    """,
                    (platform, name, parent_id, path),
                )
                category_id = int(cursor.lastrowid)
            else:
                category_id = int(row["category_id"])
            connection.execute(
                "INSERT OR IGNORE INTO rule_categories(rule_id, category_id) VALUES (?, ?)",
                (rule_id, category_id),
            )
            parent_id = category_id

    # 常用命名别名，保留清晰的主方法实现。
    create_or_update_rule = upsert_rule
    insert_rule = upsert_rule

    @staticmethod
    def _row_to_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
        return dict(row) if row is not None else None

    def get_rule(self, rule_id: int) -> dict[str, Any] | None:
        """按主键获取规则元数据。"""

        row = self.connection.execute(
            "SELECT * FROM rules WHERE id = ?", (int(rule_id),)
        ).fetchone()
        return self._row_to_dict(row)

    def get_rule_by_slug(
        self, rule_slug: str, platform: str = DEFAULT_PLATFORM
    ) -> dict[str, Any] | None:
        """按平台和规则 slug 获取元数据。"""

        row = self.connection.execute(
            "SELECT * FROM rules WHERE platform = ? AND rule_slug = ?",
            ((platform or DEFAULT_PLATFORM).strip(), str(rule_slug).strip()),
        ).fetchone()
        return self._row_to_dict(row)

    def get_rule_by_url(
        self, url: str, platform: str = DEFAULT_PLATFORM
    ) -> dict[str, Any] | None:
        """按平台和页面 URL 获取元数据。"""

        row = self.connection.execute(
            "SELECT * FROM rules WHERE platform = ? AND url = ?",
            ((platform or DEFAULT_PLATFORM).strip(), str(url).strip()),
        ).fetchone()
        return self._row_to_dict(row)

    def list_rules(self, platform: str | None = None) -> list[dict[str, Any]]:
        """按创建顺序返回规则元数据列表。"""

        if platform is None:
            rows = self.connection.execute(
                "SELECT * FROM rules ORDER BY id"
            ).fetchall()
        else:
            rows = self.connection.execute(
                "SELECT * FROM rules WHERE platform = ? ORDER BY id",
                ((platform or DEFAULT_PLATFORM).strip(),),
            ).fetchall()
        return [dict(row) for row in rows]

    def iter_rules(self, platform: str | None = None) -> Iterator[dict[str, Any]]:
        """以迭代器形式返回规则，避免大目录一次性加载到内存。"""

        yield from self.list_rules(platform)

    # ------------------------------------------------------------------
    # 版本查询与不可变快照写入
    # ------------------------------------------------------------------
    def _fetch_latest_row(self, rule_id: int) -> sqlite3.Row | None:
        return self.connection.execute(
            """
            SELECT * FROM rule_versions
            WHERE rule_id = ? AND is_latest = 1
            ORDER BY version_number DESC
            LIMIT 1
            """,
            (int(rule_id),),
        ).fetchone()

    def get_latest_version(self, rule_id: int) -> dict[str, Any] | None:
        """返回规则当前最新版本；无版本时返回 ``None``。"""

        return self._row_to_dict(self._fetch_latest_row(rule_id))

    def get_latest_version_by_slug(
        self, rule_slug: str, platform: str = DEFAULT_PLATFORM
    ) -> dict[str, Any] | None:
        """按 slug 获取最新版本快照。"""

        rule = self.get_rule_by_slug(rule_slug, platform)
        return self.get_latest_version(rule["id"]) if rule else None

    def get_rule_versions(self, rule_id: int) -> list[dict[str, Any]]:
        """按版本号倒序返回完整历史，旧内容不会被覆盖。"""

        rows = self.connection.execute(
            """
            SELECT * FROM rule_versions
            WHERE rule_id = ?
            ORDER BY version_number DESC
            """,
            (int(rule_id),),
        ).fetchall()
        return [dict(row) for row in rows]

    # 语义更直观的历史查询别名。
    get_version_history = get_rule_versions

    def latest_content_hash(self, rule_id: int) -> str | None:
        """获取最新版本哈希，用于轻量巡检。"""

        row = self._fetch_latest_row(rule_id)
        return str(row["content_hash"]) if row else None

    get_latest_content_hash = latest_content_hash

    def has_content_changed(self, rule_id: int, content_hash: str) -> bool:
        """判断新哈希是否不同；规则尚无版本时视为有变化。"""

        latest_hash = self.latest_content_hash(rule_id)
        return latest_hash != str(content_hash)

    def save_version(
        self,
        rule_id: int,
        *,
        content_text: str | None,
        content_html: str | None = None,
        version_date: str | None = None,
        content_hash: str | None = None,
        scraped_at: str | None = None,
        source_updated_at: str | None = None,
        effective_date: str | None = None,
        diff_summary: str | None = None,
        detected_at: str | None = None,
    ) -> VersionWriteResult:
        """按内容哈希写入新版本，未变化时完全跳过写入。

        新版本写入、旧版本 ``is_latest`` 更新和 changelog 插入处于同一事务
        中。发生异常会整体回滚，避免出现没有最新版本却存在 changelog 的状态。
        """

        value = "" if content_text is None else str(content_text)
        html_value = "" if content_html is None else str(content_html)
        digest = str(content_hash).strip() if content_hash else calculate_content_hash(value)
        scraped_value = scraped_at or utc_now()
        version_date_value = version_date or utc_today()
        source_updated_value = str(source_updated_at or "")
        effective_date_value = str(effective_date or "")
        rule_id_value = int(rule_id)

        connection = self.connection
        cursor = connection.cursor()
        try:
            # 对同一数据库实例的巡检写入串行化，确保 version_number 不冲突。
            cursor.execute("BEGIN IMMEDIATE")
            latest = cursor.execute(
                """
                SELECT * FROM rule_versions
                WHERE rule_id = ? AND is_latest = 1
                ORDER BY version_number DESC
                LIMIT 1
                """,
                (rule_id_value,),
            ).fetchone()
            if latest is not None and str(latest["content_hash"]) == digest:
                connection.commit()
                return VersionWriteResult(
                    version_id=int(latest["version_id"]),
                    version_number=int(latest["version_number"]),
                    changed=False,
                    to_version=int(latest["version_number"]),
                )

            next_number = int(latest["version_number"]) + 1 if latest else 1
            if latest is not None:
                cursor.execute(
                    "UPDATE rule_versions SET is_latest = 0 WHERE rule_id = ?",
                    (rule_id_value,),
                )

            cursor.execute(
                """
                INSERT INTO rule_versions
                    (rule_id, version_number, version_date, content_text,
                     content_html, content_hash, is_latest, scraped_at,
                     source_updated_at, effective_date)
                VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?, ?)
                """,
                (
                    rule_id_value,
                    next_number,
                    version_date_value,
                    value,
                    html_value,
                    digest,
                    scraped_value,
                    source_updated_value,
                    effective_date_value,
                ),
            )
            version_id = int(cursor.lastrowid)
            from_version = int(latest["version_number"]) if latest else None
            change_id: int | None = None
            summary = diff_summary or ""
            if latest is not None:
                if diff_summary is None:
                    # 延迟导入，避免数据库模块和差异模块相互导入。
                    from app.rule_center.diff_utils import generate_diff_summary

                    summary = generate_diff_summary(
                        str(latest["content_text"]), value
                    )
                cursor.execute(
                    """
                    INSERT INTO rule_changelog
                        (rule_id, from_version, to_version, diff_summary, detected_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (
                        rule_id_value,
                        from_version,
                        next_number,
                        summary,
                        detected_at or scraped_value,
                    ),
                )
                change_id = int(cursor.lastrowid)

            connection.commit()
            return VersionWriteResult(
                version_id=version_id,
                version_number=next_number,
                changed=True,
                from_version=from_version,
                to_version=next_number,
                change_id=change_id,
                diff_summary=summary,
            )
        except Exception:
            connection.rollback()
            raise
        finally:
            cursor.close()

    # ``save_rule_version`` 是给业务代码使用的语义化别名。
    save_rule_version = save_version

    def insert_version(
        self,
        rule_id: int,
        content_text: str | None,
        version_date: str | None = None,
        content_hash: str | None = None,
        is_latest: int = 1,
        scraped_at: str | None = None,
        content_html: str | None = None,
        source_updated_at: str | None = None,
        effective_date: str | None = None,
    ) -> int:
        """兼容式版本写入接口，返回 ``version_id``。

        常规巡检请优先使用 :meth:`save_version` 以获得 ``changed`` 和
        changelog 信息；本方法保留旧式位置参数调用，并同样跳过同哈希内容。
        ``is_latest=0`` 时用于极少数导入历史快照的场景，不会改变当前最新值。
        """

        if int(is_latest) == 0:
            value = "" if content_text is None else str(content_text)
            digest = str(content_hash).strip() if content_hash else calculate_content_hash(value)
            cursor = self.connection.cursor()
            try:
                with self.connection:
                    row = cursor.execute(
                        "SELECT COALESCE(MAX(version_number), 0) AS n "
                        "FROM rule_versions WHERE rule_id = ?",
                        (int(rule_id),),
                    ).fetchone()
                    next_number = int(row["n"]) + 1
                    cursor.execute(
                        """
                        INSERT INTO rule_versions
                            (rule_id, version_number, version_date, content_text,
                             content_html, content_hash, is_latest, scraped_at,
                             source_updated_at, effective_date)
                        VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?, ?)
                        """,
                        (
                            int(rule_id),
                            next_number,
                            version_date or utc_today(),
                            value,
                            content_html or "",
                            digest,
                            scraped_at or utc_now(),
                            source_updated_at or "",
                            effective_date or "",
                        ),
                    )
                    return int(cursor.lastrowid)
            finally:
                cursor.close()

        result = self.save_version(
            int(rule_id),
            content_text=content_text,
            content_html=content_html,
            version_date=version_date,
            content_hash=content_hash,
            scraped_at=scraped_at,
            source_updated_at=source_updated_at,
            effective_date=effective_date,
        )
        return result.version_id

    add_version = insert_version
    insert_new_version = insert_version

    # ------------------------------------------------------------------
    # 变更日志
    # ------------------------------------------------------------------
    def insert_changelog(
        self,
        rule_id: int,
        from_version: int,
        to_version: int,
        diff_summary: str,
        detected_at: str | None = None,
    ) -> int:
        """插入一条变更日志并返回 ``change_id``。"""

        cursor = self.connection.cursor()
        try:
            with self.connection:
                cursor.execute(
                    """
                    INSERT INTO rule_changelog
                        (rule_id, from_version, to_version, diff_summary, detected_at)
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT (rule_id, from_version, to_version)
                    DO UPDATE SET diff_summary = excluded.diff_summary,
                                  detected_at = excluded.detected_at
                    """,
                    (
                        int(rule_id),
                        int(from_version),
                        int(to_version),
                        str(diff_summary or ""),
                        detected_at or utc_now(),
                    ),
                )
                row = cursor.execute(
                    """
                    SELECT change_id FROM rule_changelog
                    WHERE rule_id = ? AND from_version = ? AND to_version = ?
                    """,
                    (int(rule_id), int(from_version), int(to_version)),
                ).fetchone()
                if row is None:  # pragma: no cover - 由主键约束保证不会发生
                    raise RuntimeError("变更日志写入后无法读取")
                return int(row["change_id"])
        finally:
            cursor.close()

    record_changelog = insert_changelog
    add_changelog = insert_changelog

    def get_changelogs(self, rule_id: int | None = None) -> list[dict[str, Any]]:
        """查询变更日志，按发现时间倒序返回。"""

        if rule_id is None:
            rows = self.connection.execute(
                "SELECT * FROM rule_changelog ORDER BY detected_at DESC, change_id DESC"
            ).fetchall()
        else:
            rows = self.connection.execute(
                """
                SELECT * FROM rule_changelog
                WHERE rule_id = ?
                ORDER BY to_version DESC, detected_at DESC, change_id DESC
                """,
                (int(rule_id),),
            ).fetchall()
        return [dict(row) for row in rows]

    list_changelogs = get_changelogs

    def get_changelog(self, change_id: int) -> dict[str, Any] | None:
        """按主键获取单条变更日志。"""

        row = self.connection.execute(
            "SELECT * FROM rule_changelog WHERE change_id = ?",
            (int(change_id),),
        ).fetchone()
        return self._row_to_dict(row)


# 兼容不同调用方可能采用的类名。
RuleDatabase = DatabaseManager
Database = DatabaseManager
SQLiteDatabase = DatabaseManager


def initialize_database(db_path: str | Path = DEFAULT_DATABASE_PATH) -> DatabaseManager:
    """创建并返回已初始化的数据库对象。"""

    return DatabaseManager(db_path)


__all__ = [
    "DEFAULT_DATABASE_PATH",
    "DEFAULT_PLATFORM",
    "SCHEMA_SQL",
    "Database",
    "DatabaseManager",
    "RuleDatabase",
    "SQLiteDatabase",
    "VersionWriteResult",
    "calculate_content_hash",
    "hash_content",
    "hash_text",
    "initialize_database",
    "normalize_category_path",
    "utc_now",
    "utc_today",
]
