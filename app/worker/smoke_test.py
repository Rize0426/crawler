"""容器内 worker 配置冒烟检查。"""

from app.settings import get_settings
from app.worker.actors import parse_import, run_product


def main() -> None:
    settings = get_settings()
    assert settings.database_url.startswith("postgresql+")
    assert settings.redis_url.startswith("redis://")
    assert parse_import.actor_name and run_product.actor_name
    print("worker smoke test passed")


if __name__ == "__main__":
    main()
