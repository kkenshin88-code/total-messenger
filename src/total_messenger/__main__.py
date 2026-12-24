"""`uv run python -m total_messenger` → http://127.0.0.1:8787/market/chat"""

from __future__ import annotations

import argparse
from pathlib import Path

import uvicorn

from .app import create_app
from .config import HOST, Settings
from .logsafe import setup_logging


def main() -> None:
    parser = argparse.ArgumentParser(prog="total_messenger")
    parser.add_argument("--data-dir", type=Path, help="대화 DB·토큰 금고 폴더 (기본: data/)")
    args = parser.parse_args()

    setup_logging()
    settings = Settings.from_env()
    if args.data_dir:
        settings.data_dir = args.data_dir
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
