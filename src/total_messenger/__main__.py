"""`uv run python -m total_messenger` → http://127.0.0.1:8787/market/chat"""

from __future__ import annotations

import uvicorn

from .app import create_app
from .config import HOST, Settings
from .logsafe import setup_logging


def main() -> None:
    setup_logging()
    settings = Settings.from_env()
    uvicorn.run(
        create_app(settings),
        host=HOST,  # 항상 127.0.0.1
        port=settings.port,
        proxy_headers=False,
        server_header=False,
        log_config=None,
    )


if __name__ == "__main__":
    main()
