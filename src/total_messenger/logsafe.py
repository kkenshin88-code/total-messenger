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


# 요청 URL(텔레그램은 경로에 봇 토큰이 있다)을 로그로 남기는 라이브러리 로거
_URL_LOGGERS = ("httpx", "httpcore", "httpx2", "httpcore2")


def protect_library_loggers() -> None:
    """라이브러리 로거 자체에 마스킹 필터를 달고 INFO 요청 로그를 끈다.

    로거에 단 필터는 어느 핸들러로 가든(pytest caplog 포함) 먼저 적용된다.
    """
    for name in _URL_LOGGERS:
        lg = logging.getLogger(name)
        lg.setLevel(logging.WARNING)
        if not any(isinstance(f, MaskSecretsFilter) for f in lg.filters):
            lg.addFilter(MaskSecretsFilter())


def setup_logging(level: int = logging.INFO) -> None:
    handler = logging.StreamHandler()
    handler.addFilter(MaskSecretsFilter())
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(level)
    protect_library_loggers()
