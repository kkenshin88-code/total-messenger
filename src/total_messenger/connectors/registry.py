"""설정과 금고를 보고 플랫폼별 커넥터를 만든다. 앱은 이 모듈만 부른다."""

from __future__ import annotations

from typing import Any

from .base import Connector
from .mock import MockConnector, mock_room_ids
from .telegram_business import (
    TelegramBusinessConnector,
    TelegramError,
    is_valid_token_format,
    validate_token,
)

TELEGRAM_TOKEN_KEY = "telegram_bot_token"


class SetupError(Exception):
    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(code)
        self.code = code
        self.detail = detail


def stale_room_ids(connector: Connector) -> list[str]:
    """실제 커넥터로 바뀐 플랫폼에서 지워야 할 Mock 가짜 방."""
    return [] if connector.mode == "mock" else mock_room_ids(connector.platform)


def mock_connector(platform: str, mock_opts: dict[str, Any]) -> Connector:
    return MockConnector(platform, **mock_opts)


def build_connectors(vault, mock_opts: dict[str, Any], transport=None) -> list[Connector]:
    """카톡은 4단계 전까지 Mock. 텔레그램은 금고에 봇 토큰이 있으면 실제 봇."""
    connectors: list[Connector] = [mock_connector("kakao", mock_opts)]
    token = vault.get(TELEGRAM_TOKEN_KEY) if vault is not None else None
    if token:
        connectors.append(TelegramBusinessConnector(token.decode(), transport=transport))
    else:
        connectors.append(mock_connector("telegram", mock_opts))
    return connectors


async def configure_telegram(vault, token: str, transport=None) -> tuple[Connector, dict]:
    """토큰을 getMe로 확인하고 금고에 저장한 뒤 실제 커넥터를 돌려준다."""
    token = token.strip()
    if not is_valid_token_format(token):
        raise SetupError("token_format")
    try:
        bot = await validate_token(token, transport)
    except TelegramError as exc:
        raise SetupError(
            "token_rejected" if exc.status == 401 else "telegram_unreachable", exc.description[:120]
        ) from None
    vault.put(TELEGRAM_TOKEN_KEY, token.encode())
    return TelegramBusinessConnector(token, transport=transport), {
        "username": bot.get("username", ""),
        "can_connect_to_business": bool(bot.get("can_connect_to_business", False)),
    }


def clear_telegram(vault, mock_opts: dict[str, Any]) -> Connector:
    vault.delete(TELEGRAM_TOKEN_KEY)
    return mock_connector("telegram", mock_opts)
