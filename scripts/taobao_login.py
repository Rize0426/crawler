"""在本机以人工方式登录淘宝，并导出供 worker 只读使用的 Playwright 登录态。"""

from __future__ import annotations

import argparse
import json
import os
import signal
import sys
import threading
from pathlib import Path

from playwright.sync_api import sync_playwright

# 直接以 ``python /app/scripts/taobao_login.py`` 启动时，显式加入项目根目录。
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.product_sources.taobao_browser import taobao_browser_context


def build_parser() -> argparse.ArgumentParser:
    """构建登录态导出命令参数，不接收密码或 Cookie 文本。"""

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--profile-dir",
        default="storage/taobao-login-profile",
        help="本机临时浏览器配置目录，建议使用专用淘宝服务账号",
    )
    parser.add_argument(
        "--state-file",
        default="storage/taobao-auth/taobao-storage-state.json",
        help="导出的 Playwright 登录态 JSON 文件路径",
    )
    parser.add_argument("--url", default="https://www.taobao.com", help="登录后打开的淘宝地址")
    parser.add_argument(
        "--browser-path",
        default=os.environ.get("TAOBAO_CHROME_PATH", ""),
        help="可选的本机 Chrome/Chromium 可执行文件路径",
    )
    parser.add_argument(
        "--maintenance-mode",
        action="store_true",
        help="供 noVNC 容器使用：保持浏览器运行，收到停止信号后安全关闭",
    )
    return parser


def _wait_for_stop_signal() -> None:
    """等待容器停止信号，确保 Chromium 有机会完整写回 Profile。"""

    stopped = threading.Event()

    def handle_stop(_signum: int, _frame: object) -> None:
        stopped.set()

    signal.signal(signal.SIGINT, handle_stop)
    signal.signal(signal.SIGTERM, handle_stop)
    while not stopped.wait(1):
        pass


def main() -> int:
    """打开可见浏览器，等待人工完成登录，再写出登录态文件。"""

    args = build_parser().parse_args()
    profile_dir = Path(args.profile_dir).expanduser().resolve()
    state_file = Path(args.state_file).expanduser().resolve()
    profile_dir.mkdir(parents=True, exist_ok=True)
    state_file.parent.mkdir(parents=True, exist_ok=True)
    browser_path: Path | None = None
    if args.browser_path:
        browser_path = Path(args.browser_path).expanduser().resolve()
        if not browser_path.is_file():
            raise FileNotFoundError(f"本机浏览器路径不存在：{browser_path}")

    with sync_playwright() as playwright:
        with taobao_browser_context(
            playwright,
            headed=True,
            profile_dir=profile_dir,
            browser_path=browser_path,
        ) as context:
            page = context.pages[0] if context.pages else context.new_page()
            page.goto(args.url, wait_until="domcontentloaded", timeout=45_000)
            print("请在打开的浏览器中人工完成淘宝登录；不要把密码或 Cookie 发送到聊天窗口。")
            if args.maintenance_mode:
                print("登录完成后停止维护容器，浏览器会安全关闭并写回持久化 Profile。")
                _wait_for_stop_signal()
            else:
                input("确认已登录并能看到淘宝页面后按 Enter 导出登录态：")

            # 导出 session 凭据
            context.storage_state(path=str(state_file))

    print(f"登录态已写入：{state_file}")
    print(f"持久化 Profile 已写入：{profile_dir}")

    # 简易自检输出
    try:
        with open(state_file, encoding="utf-8") as f:
            cookie_names = {c.get("name") for c in json.load(f).get("cookies", [])}
            print(f"凭证校验 -> cookie2: {'cookie2' in cookie_names}, unb: {'unb' in cookie_names}")
    except Exception:
        pass

    return 0


if __name__ == "__main__":
    raise SystemExit(main())