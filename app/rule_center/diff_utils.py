"""规则正文的条款级差异计算工具。

本模块只依赖 Python 标准库，既可以处理抓取器输出的 Markdown，也可以处理
未清洗的 HTML 字符串。差异结果以条款为粒度，便于直接保存到 SQLite 的
``rule_changelog.diff_summary`` 字段。
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from html import unescape
from html.parser import HTMLParser
import re
from typing import Iterable, List, Sequence

from difflib import SequenceMatcher


class _HTMLTextExtractor(HTMLParser):
    """将正文 HTML 转换为保留基本段落边界的纯文本。"""

    _BLOCK_TAGS = {
        "address",
        "article",
        "aside",
        "blockquote",
        "br",
        "div",
        "dd",
        "dl",
        "dt",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "li",
        "ol",
        "p",
        "pre",
        "section",
        "table",
        "td",
        "th",
        "tr",
        "ul",
    }

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._parts: List[str] = []
        self._ignored_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() in {"script", "style", "noscript", "template"}:
            self._ignored_depth += 1
            return
        if self._ignored_depth:
            return
        if tag.lower() in self._BLOCK_TAGS:
            self._parts.append("\n")

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if self._ignored_depth:
            return
        if tag.lower() in self._BLOCK_TAGS:
            self._parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() in {"script", "style", "noscript", "template"}:
            self._ignored_depth = max(0, self._ignored_depth - 1)
            return
        if self._ignored_depth:
            return
        if tag.lower() in self._BLOCK_TAGS:
            self._parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self._ignored_depth:
            return
        self._parts.append(data)

    def text(self) -> str:
        return "".join(self._parts)


@dataclass(frozen=True)
class ClauseChange:
    """单条款变更记录。

    ``old_index`` 和 ``new_index`` 使用从 1 开始的条款序号；新增条款没有
    ``old_index``，删除条款没有 ``new_index``。
    """

    change_type: str
    old_text: str = ""
    new_text: str = ""
    old_index: int | None = None
    new_index: int | None = None

    def to_dict(self) -> dict[str, object]:
        """返回可序列化的字典，便于日志和 API 使用。"""

        return asdict(self)


@dataclass(frozen=True)
class DiffResult:
    """正文差异结果及其中文摘要。"""

    changes: tuple[ClauseChange, ...]
    summary: str
    old_clause_count: int
    new_clause_count: int

    @property
    def has_changes(self) -> bool:
        """是否存在正文差异。"""

        return bool(self.changes)

    @property
    def changed(self) -> bool:
        """``has_changes`` 的简短别名。"""

        return self.has_changes

    def to_dict(self) -> dict[str, object]:
        """返回适合 JSON 输出或测试断言的普通字典。"""

        return {
            "changes": [change.to_dict() for change in self.changes],
            "summary": self.summary,
            "old_clause_count": self.old_clause_count,
            "new_clause_count": self.new_clause_count,
            "has_changes": self.has_changes,
        }


# 识别 Markdown 标题、无序列表、有序列表和复选框条款。
_LIST_OR_HEADING_RE = re.compile(
    r"^(?:#{1,6}\s+|[-*+]\s+|\d+[.)]\s+|\[[ xX]\]\s+)"
)
_WHITESPACE_RE = re.compile(r"[ \t\f\v]+")
_MULTI_NEWLINE_RE = re.compile(r"\n{2,}")


def html_to_text(content: str | None) -> str:
    """将 HTML 转为文本；普通 Markdown/纯文本会原样返回。

    这里不主动判断 ``content`` 是否完整 HTML，而是只要出现标签样式就
    尝试解析。解析失败时回退到去标签的轻量处理，避免单个坏页面中断巡检。
    """

    if content is None:
        return ""
    value = str(content)
    if not re.search(r"<\/?[A-Za-z][^>]*>", value):
        return unescape(value)

    parser = _HTMLTextExtractor()
    try:
        parser.feed(value)
        parser.close()
        return unescape(parser.text())
    except Exception:
        # 解析器属于标准库，理论上很少失败；回退逻辑只用于容错。
        return unescape(re.sub(r"<[^>]*>", " ", value))


def normalize_text(content: str | None) -> str:
    """规范化正文空白，消除网页渲染产生的无意义格式差异。"""

    text = html_to_text(content).replace("\r\n", "\n").replace("\r", "\n")
    lines: list[str] = []
    for raw_line in text.split("\n"):
        # 不压缩中文字符之间的空格，只处理重复的横向空白。
        line = _WHITESPACE_RE.sub(" ", raw_line).strip()
        lines.append(line)

    # 连续空行归一化，首尾空行不参与差异计算。
    normalized = _MULTI_NEWLINE_RE.sub("\n\n", "\n".join(lines))
    return normalized.strip()


def split_into_clauses(content: str | None) -> list[str]:
    """把正文拆成适合对比的条款列表。

    空行通常代表段落边界；标题和列表项即使连续出现，也各自视为一条
    条款。普通段落中的软换行会合并为空格，避免页面换行造成大量误报。
    """

    text = normalize_text(content)
    if not text:
        return []

    clauses: list[str] = []
    for block in re.split(r"\n\s*\n", text):
        lines = [line.strip() for line in block.split("\n") if line.strip()]
        if not lines:
            continue

        # 一个块中只要含有标题/列表项，就按行拆分；否则将软换行合并。
        if any(_LIST_OR_HEADING_RE.match(line) for line in lines):
            clauses.extend(lines)
        else:
            clauses.append(" ".join(lines))
    return clauses


def _pair_replaced_clauses(
    old_clauses: Sequence[str],
    new_clauses: Sequence[str],
    old_start: int,
    old_end: int,
    new_start: int,
    new_end: int,
) -> Iterable[ClauseChange]:
    """将 SequenceMatcher 的 replace 区间拆成修改/新增/删除事件。"""

    old_part = old_clauses[old_start:old_end]
    new_part = new_clauses[new_start:new_end]
    common = min(len(old_part), len(new_part))
    for offset in range(common):
        yield ClauseChange(
            change_type="modified",
            old_text=old_part[offset],
            new_text=new_part[offset],
            old_index=old_start + offset + 1,
            new_index=new_start + offset + 1,
        )
    for offset, value in enumerate(old_part[common:], start=common):
        yield ClauseChange(
            change_type="deleted",
            old_text=value,
            old_index=old_start + offset + 1,
        )
    for offset, value in enumerate(new_part[common:], start=common):
        yield ClauseChange(
            change_type="added",
            new_text=value,
            new_index=new_start + offset + 1,
        )


def _shorten(text: str, max_length: int = 240) -> str:
    """限制日志单条款长度，避免异常长正文撑爆控制台或数据库索引。"""

    value = re.sub(r"\s+", " ", text).strip()
    if len(value) <= max_length:
        return value
    return value[: max_length - 1].rstrip() + "…"


def summarize_changes(changes: Sequence[ClauseChange]) -> str:
    """把条款变更格式化为可读的中文摘要。"""

    pieces: list[str] = []
    for change in changes:
        if change.change_type == "added":
            pieces.append(
                f"新增第{change.new_index}条：{_shorten(change.new_text)}"
            )
        elif change.change_type == "deleted":
            pieces.append(
                f"删除第{change.old_index}条：{_shorten(change.old_text)}"
            )
        else:
            pieces.append(
                "修改第{}条：原文「{}」；新文「{}」".format(
                    change.new_index or change.old_index,
                    _shorten(change.old_text),
                    _shorten(change.new_text),
                )
            )
    return "\n".join(pieces)


def calculate_diff(old_text: str | None, new_text: str | None) -> DiffResult:
    """计算新旧正文的条款级差异。

    ``autojunk=False`` 是有意设置的：规则正文可能包含大量相似短条款，
    自动启发式会误把它们当作噪声，从而漏掉实际修改。
    """

    old_clauses = split_into_clauses(old_text)
    new_clauses = split_into_clauses(new_text)
    matcher = SequenceMatcher(None, old_clauses, new_clauses, autojunk=False)
    changes: list[ClauseChange] = []

    for tag, old_start, old_end, new_start, new_end in matcher.get_opcodes():
        if tag == "equal":
            continue
        if tag == "delete":
            changes.extend(
                ClauseChange(
                    change_type="deleted",
                    old_text=old_clauses[index],
                    old_index=index + 1,
                )
                for index in range(old_start, old_end)
            )
        elif tag == "insert":
            changes.extend(
                ClauseChange(
                    change_type="added",
                    new_text=new_clauses[index],
                    new_index=index + 1,
                )
                for index in range(new_start, new_end)
            )
        elif tag == "replace":
            changes.extend(
                _pair_replaced_clauses(
                    old_clauses,
                    new_clauses,
                    old_start,
                    old_end,
                    new_start,
                    new_end,
                )
            )

    return DiffResult(
        changes=tuple(changes),
        summary=summarize_changes(changes),
        old_clause_count=len(old_clauses),
        new_clause_count=len(new_clauses),
    )


# 以下别名便于与不同调用方的命名习惯兼容。
compute_diff = calculate_diff
compare_text = calculate_diff
compute_clause_diff = calculate_diff


def generate_diff_summary(old_text: str | None, new_text: str | None) -> str:
    """直接返回差异摘要；无变化时返回空字符串。"""

    return calculate_diff(old_text, new_text).summary


def diff_summary(old_text: str | None, new_text: str | None) -> str:
    """``generate_diff_summary`` 的简短别名。"""

    return generate_diff_summary(old_text, new_text)


build_diff_summary = generate_diff_summary


__all__ = [
    "ClauseChange",
    "DiffResult",
    "calculate_diff",
    "compare_text",
    "compute_clause_diff",
    "compute_diff",
    "build_diff_summary",
    "diff_summary",
    "generate_diff_summary",
    "html_to_text",
    "normalize_text",
    "split_into_clauses",
    "summarize_changes",
]
