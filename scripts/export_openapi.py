"""导出当前 FastAPI OpenAPI，供前端类型生成与 CI 漂移检查使用。"""

import json
from pathlib import Path

from app.api.main import app


target = Path("frontend/openapi.json")
target.parent.mkdir(parents=True, exist_ok=True)
target.write_text(json.dumps(app.openapi(), ensure_ascii=False, indent=2), encoding="utf-8")
print(target)
