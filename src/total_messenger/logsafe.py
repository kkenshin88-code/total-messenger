"""로그·예외 메시지에서 시크릿을 가린다."""

from __future__ import annotations

import logging
import re

# 텔레그램 봇 토큰 형태
_TOKEN = re.compile(r"\d+:[A-Za-z0-9_-]{30,}")


def mask_secrets(text: str) -> str:
    return _TOKEN.sub("***", text)


class MaskSecretsFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        msg = record.getMessage()
        masked = mask_secrets(msg)
        if masked != msg:
            record.msg, record.args = masked, None
        return True


def setup_logging(level: int = logging.INFO) -> None:
    handler = logging.StreamHandler()
    handler.addFilter(MaskSecretsFilter())
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(level)
