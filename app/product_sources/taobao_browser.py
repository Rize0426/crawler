"""淘宝采集使用的 Playwright 浏览器上下文辅助函数。"""

from __future__ import annotations

import os
import time
from collections.abc import Callable, Generator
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
    """读取可选登录态路径；是否存在由实际启动上下文时单独校验。"""

    value = os.environ.get("TAOBAO_STORAGE_STATE", "").strip()
    if not value:
        return None
    # 不提前 resolve，保证容器绝对路径和 Windows 测试路径都按配置原样审计。
    return Path(value).expanduser()


def _profile_lock_timeout_seconds() -> float:
    """读取 Profile 互斥等待上限，非法值回退到两分钟。"""

    try:
        return max(0.0, float(os.environ.get("TAOBAO_PROFILE_LOCK_TIMEOUT_SECONDS", "120")))
    except (TypeError, ValueError):
        return 120.0


def _acquire_profile_lock(handle: Any) -> None:
    """用操作系统文件锁占用一个 Profile，避免多个 Chromium 同时写入。"""

    handle.seek(0)
    if os.name == "nt":
        import msvcrt

        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        import fcntl

        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)


def _release_profile_lock(handle: Any) -> None:
    """释放与 Profile 生命周期绑定的操作系统文件锁。"""

    handle.seek(0)
    if os.name == "nt":
        import msvcrt

        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        import fcntl

        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


@contextmanager
def _profile_lock(profile_dir: Path) -> Generator[None, None, None]:
    """在持久 Profile 外侧建立可跨进程的互斥，超时即明确失败。"""

    # 锁必须位于 Profile 内部；Docker 只共享该目录，父目录是各容器独立层。
    lock_path = profile_dir / ".crawler-profile.lock"
    profile_dir.mkdir(parents=True, exist_ok=True)
    handle = lock_path.open("a+b")
    # Windows 的 msvcrt.locking 需要文件至少有一个字节；Unix 写入也无副作用。
    handle.seek(0)
    handle.write(b"0")
    handle.flush()
    timeout = _profile_lock_timeout_seconds()
    deadline = time.monotonic() + timeout
    acquired = False
    try:
        while True:
            try:
                _acquire_profile_lock(handle)
                acquired = True
                break
            except OSError as error:
                if timeout <= 0 or time.monotonic() >= deadline:
                    raise RuntimeError(
                        f"淘宝 Profile 正被其他进程使用，等待 {timeout:g} 秒后仍未取得锁：{profile_dir}"
                    ) from error
                time.sleep(min(0.25, max(0.01, deadline - time.monotonic())))
        yield
    finally:
        if acquired:
            _release_profile_lock(handle)
        handle.close()


def _existing_storage_state_path() -> Path | None:
    """在真正启动浏览器前校验登录态文件，避免静默退回匿名访问。"""

    path = _storage_state_path()
    if path and not path.is_file():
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


def _launch_options(headed: bool, *, persistent_profile: bool = False) -> dict[str, Any]:
    """构造淘宝专用启动参数，彻底消除自动化标记与受控横幅。"""

    options: dict[str, Any] = {"headless": not headed}
    if persistent_profile:
        options.update({
            "args": [
                "--disable-blink-features=AutomationControlled",
                "--no-sandbox",
                "--disable-dev-shm-usage",
                "--disable-infobars",
            ],
            "ignore_default_args": ["--enable-automation"],
        })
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
    prelaunch_check: Callable[[Path | None], None] | None = None,
) -> Generator[BrowserContext, None, None]:
    """创建淘宝浏览器上下文，并在持久 Profile 锁内执行启动前保护检查。"""

    target_profile = profile_dir or _profile_dir_path()
    executable = str(browser_path) if browser_path else _chrome_path()
    launch_kwargs = _launch_options(headed=headed, persistent_profile=bool(target_profile))
    if executable:
        launch_kwargs["executable_path"] = executable

    context: BrowserContext
    browser = None

    if target_profile:
        # 持久 Profile 依赖 Xvfb 提供有头显示；请求方即使省略 headed 也不能退回无头模式。
        launch_kwargs["headless"] = False
        launch_kwargs["locale"] = "zh-CN"
        with _profile_lock(target_profile):
            # 冷却与滚动预算检查必须位于 Profile 锁内，避免等待中的任务紧贴启动。
            if prelaunch_check:
                prelaunch_check(target_profile)
            context = playwright.chromium.launch_persistent_context(
                str(target_profile),
                viewport={"width": 1440, "height": 900},
                **launch_kwargs,
            )
            # 注入防反爬 JS 补丁：覆盖 navigator.webdriver。
            context.add_init_script("Object.defineProperty(navigator, 'webdriver', {get: () => undefined})")
            try:
                yield context
            finally:
                context.close()
        return

    state_file = _existing_storage_state_path()
    if prelaunch_check:
        prelaunch_check(None)
    browser = playwright.chromium.launch(**launch_kwargs)
    context_kwargs: dict[str, Any] = {"locale": "zh-CN"}
    if state_file:
        context_kwargs["storage_state"] = str(state_file)
    context = browser.new_context(**context_kwargs)

    # 注入防反爬 JS 补丁：覆盖 navigator.webdriver。
    context.add_init_script("Object.defineProperty(navigator, 'webdriver', {get: () => undefined})")
    try:
        yield context
    finally:
        context.close()
        browser.close()
