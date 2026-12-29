"""Clean the shared artifact cache now: ``python -m app.workers.cache_cleanup``."""

from __future__ import annotations

from app.config.factory import build_cache_retention
from app.config.logging import configure_logging
from app.config.settings import Settings


def main() -> int:
    settings = Settings()
    configure_logging(settings.log_level)
    result = build_cache_retention(settings).run()
    if result is None:
        print("cache cleanup skipped: Redis is unavailable")
        return 1
    print(result)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
