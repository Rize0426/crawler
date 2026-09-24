"""单图生图工作流的命令行入口。"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path

from app.domain.contracts import ImageTextLanguage
from app.product_sources.contracts import ProductSourceKind
from app.single_image_generation.workflow import DEFAULT_OUTPUT_ROOT, run_single_image_generation


def build_parser() -> argparse.ArgumentParser:
    """构建可供 BAT 和人工排障复用的命令行参数。"""

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--input",
        default="",
        help="单张图片路径或仅含一张图片的目录；默认 resources/single-image-input",
    )
    parser.add_argument("--output-dir", default="", help="可选的固定输出目录")
    parser.add_argument("--headed", action="store_true", help="浏览器回退时显示 Chrome 窗口")
    parser.add_argument("--skip-images", action="store_true", help="完成采集、筛选和提示词，但不调用生图接口")
    parser.add_argument("--source", choices=[source.value for source in ProductSourceKind], default="amazon")
    parser.add_argument("--image-text-language", choices=[language.value for language in ImageTextLanguage], default="en")
    parser.add_argument("--product-title", default="", help="可选的商品标题")
    parser.add_argument("--product-name", default="", help="可选的商品名称")
    parser.add_argument("--product-info", default="", help="可选的商品信息")
    return parser


def main() -> int:
    """运行一次单图任务，并用退出码标识六图是否完整生成。"""

    args = build_parser().parse_args()
    requested_output = Path(args.output_dir).resolve() if args.output_dir else None
    try:
        report = run_single_image_generation(
            args.input,
            output_dir=requested_output,
            headed=args.headed,
            skip_images=args.skip_images,
            product_source=args.source,
            image_text_language=args.image_text_language,
            product_title=args.product_title,
            product_name=args.product_name,
            product_info=args.product_info,
        )
        return 0 if report["status"] in {"completed", "prepared"} else 1
    except Exception as error:
        # 失败报告写入本次最新目录，让双击 BAT 的用户在窗口关闭后仍可排查。
        destination = requested_output
        if destination is None and DEFAULT_OUTPUT_ROOT.is_dir():
            runs = sorted(
                (path for path in DEFAULT_OUTPUT_ROOT.iterdir() if path.is_dir()),
                key=lambda path: path.stat().st_mtime,
                reverse=True,
            )
            destination = runs[0] if runs else None
        failure = {
            "status": "failed",
            "error_type": type(error).__name__,
            "error": str(error),
            "failed_at": datetime.now().astimezone().isoformat(),
        }
        if destination and destination.is_dir():
            (destination / "fatal_error.json").write_text(
                json.dumps(failure, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            failure["output_dir"] = str(destination.resolve())
        print(f"单图生图失败：{type(error).__name__}: {error}", file=sys.stderr)
        if destination:
            print(f"失败报告：{destination.resolve() / 'fatal_error.json'}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
