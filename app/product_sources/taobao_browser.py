"""淘宝采集使用的 Playwright 浏览器上下文辅助函数。"""

from __future__ import annotations

import os
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from playwright.sync_api import BrowserContext, Playwright


def _profile_dir_path() -> Path | None:
    value = os.environ.get("TAOBAO_PROFILE_DIR", "").strip()
    if not value:
        return None
    path = Path(value).expanduser().resolve()
    path.mkdir(parents=True, exist_ok=True)
    return path


def _storage_state_path() -> Path | None:
    value = os.environ.get("TAOBAO_STORAGE_STATE", "").strip()
    if not value:
        return None
    path = Path(value).expanduser().resolve()
    if not path.is_file():
        raise FileNotFoundError(f"淘宝登录态文件不存在：{path}")
    return path


def taobao_authentication_mode() -> str:
    """返回当前淘宝浏览器配置对应的认证模式：persistent_profile、storage_state 或 anonymous。"""

    if _profile_dir_path():
        return "persistent_profile"
    if _storage_state_path():
        return "storage_state"
    return "anonymous"


def _chrome_path() -> str | None:
    value = os.environ.get("TAOBAO_CHROME_PATH", "").strip()
    return value or None


def _launch_options(headed: bool) -> dict[str, Any]:
    """构造淘宝专用启动参数，彻底消除自动化标记与受控横幅。"""

    options: dict[str, Any] = {
        "headless": not headed,
        "args": [
            "--disable-blink-features=AutomationControlled",
            "--no-sandbox",
            "--disable-dev-shm-usage",
            "--disable-infobars",
        ],
        "ignore_default_args": ["--enable-automation"],
    }
    chrome = _chrome_path()
    if chrome:
        options["executable_path"] = chrome
    return options


@contextmanager
def taobao_browser_context(
    playwright: Playwright,
    *,
    headed: bool = False,
    profile_dir: Path | None = None,
    browser_path: Path | None = None,
) -> Generator[BrowserContext, None, None]:
    """创建适用于淘宝访问的浏览器上下文，抹除自动化指纹特征。"""

    target_profile = profile_dir or _profile_dir_path()
    executable = str(browser_path) if browser_path else _chrome_path()
    launch_kwargs = _launch_options(headed=headed)
    if executable:
        launch_kwargs["executable_path"] = executable

    context: BrowserContext
    browser = None

    if target_profile:
        context = playwright.chromium.launch_persistent_context(
            user_data_dir=str(target_profile),
            viewport={"width": 1440, "height": 900},
            **launch_kwargs,
        )
    else:
        state_file = _storage_state_path()
        browser = playwright.chromium.launch(**launch_kwargs)
        context_kwargs: dict[str, Any] = {"viewport": {"width": 1440, "height": 900}}
        if state_file:
            context_kwargs["storage_state"] = str(state_file)
        context = browser.new_context(**context_kwargs)

    # 注入防反爬 JS 补丁：覆盖 navigator.webdriver
    context.add_init_script("Object.defineProperty(navigator, 'webdriver', {get: () => undefined})")

    try:
        yield context
    finally:
        context.close()
        if browser is not None:
            browser.close()