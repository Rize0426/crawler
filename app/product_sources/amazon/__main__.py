"""支持 python -m app.product_sources.amazon 的采集命令入口。"""

from app.product_sources.amazon.collector import main


if __name__ == "__main__":
    raise SystemExit(main())
