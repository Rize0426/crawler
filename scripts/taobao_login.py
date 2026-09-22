"""在本机以人工方式登录淘宝，并导出供 worker 只读使用的 Playwright 登录态。"""

from __future__ import annotations

import argparse
import os
from pathlib import Path

from playwright.sync_api import sync_playwright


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
    return parser


def main() -> int:
    """打开可见浏览器，等待人工完成登录，再写出登录态文件。"""

    args = build_parser().parse_args()
    profile_dir = Path(args.profile_dir).expanduser().resolve()
    state_file = Path(args.state_file).expanduser().resolve()
    profile_dir.mkdir(parents=True, exist_ok=True)
    state_file.parent.mkdir(parents=True, exist_ok=True)
    options = {"headless": False}
    if args.browser_path:
        browser_path = Path(args.browser_path).expanduser().resolve()
        if not browser_path.is_file():
            raise FileNotFoundError(f"本机浏览器路径不存在：{browser_path}")
        options["executable_path"] = str(browser_path)

    with sync_playwright() as playwright:
        context = playwright.chromium.launch_persistent_context(str(profile_dir), **options)
        page = context.pages[0] if context.pages else context.new_page()
        page.goto(args.url, wait_until="domcontentloaded", timeout=45_000)
        print("请在打开的浏览器中人工完成淘宝登录；不要把密码或 Cookie 发送到聊天窗口。")
        input("确认已登录并能看到淘宝页面后按 Enter 导出登录态：")
        context.storage_state(path=str(state_file))
        context.close()
    print(f"登录态已写入：{state_file}")
    print("请将该文件所在目录以只读方式挂载给 worker，并设置 TAOBAO_STORAGE_STATE。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
