"""为可审计运行产物提供序列化工具。"""

from __future__ import annotations

import json
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator


@contextmanager
def atomic_output_path(path: Path) -> Iterator[Path]:
    """在目标同目录生成临时路径，成功后以原子替换发布完整文件。"""

    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.stem}.{uuid.uuid4().hex}.tmp{path.suffix}")
    try:
        yield temporary
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def atomic_write_text(path: Path, value: str, *, encoding: str = "utf-8") -> None:
    """完整写入文本后再发布，保留已有目标直到新内容落盘成功。"""

    with atomic_output_path(path) as temporary:
        temporary.write_text(value, encoding=encoding)


def save_json(path: Path, value: Any) -> None:
    """写入便于查看的 UTF-8 JSON，并保留商品中的非 ASCII 文本。"""

    atomic_write_text(
        path, json.dumps(value, ensure_ascii=False, indent=2, default=str), encoding="utf-8",
    )
