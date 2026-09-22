"""请求级依赖：当前版本提供可替换的用户标识与所有权校验入口。"""

from fastapi import Header, HTTPException

from app.settings import get_settings


def current_user_id(x_user_id: str | None = Header(default=None)) -> str:
    """开发环境默认本地用户；生产环境必须由反向代理注入认证身份。"""

    settings = get_settings()
    if x_user_id:
        return x_user_id[:120]
    if settings.app_env == "production":
        raise HTTPException(status_code=401, detail="需要登录")
    return "local"
