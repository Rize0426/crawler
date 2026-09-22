"""为可审计运行产物提供序列化工具。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

def save_json(path: Path, value: Any) -> None:
    """写入便于查看的 UTF-8 JSON，并保留商品中的非 ASCII 文本。"""

    path.write_text(json.dumps(value, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
