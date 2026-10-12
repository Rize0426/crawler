"""支持 python -m app.pipeline 的模块入口。"""

from app.pipeline.cli import main


if __name__ == "__main__":
    raise SystemExit(main())
