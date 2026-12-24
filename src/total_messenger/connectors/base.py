"""Connector 프로토콜과 공통 모델. 서비스 계층은 이 모듈만 안다."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol, runtime_checkable

from pydantic import BaseModel, Field


class Attachment(BaseModel):
    idx: int = 0
    name: str
    mime: str = "application/octet-stream"
    size: int = 0
    sha256: str = ""


class InboundMessage(BaseModel):
    platform: str
    room_id: str = Field(min_length=1, max_length=200)
    room_name: str = Field(default="", max_length=200)
    room_kind: str = "group"
    external_id: str = Field(min_length=1, max_length=100)
    direction: Literal["in", "out"] = "in"
    sender_id: str = ""
    sender_name: str = ""
    msg_type: str = "text"
    body: str = Field(default="", max_length=100_000)
    attachments: list[Attachment] = []
    msg_ms: int
    edited: bool = False  # True면 기존 메시지 본문 수정


class OutboundMessage(BaseModel):
    platform: str
    room_id: str
    client_ref: str
    body: str = ""
    attachments: list[Attachment] = []
    # 첨부 원본 바이트(attachments와 같은 순서). 직렬화·로그에 넣지 않는다.
    files: list[bytes] = Field(default_factory=list, exclude=True, repr=False)


class SendResult(BaseModel):
    ok: bool
    external_id: str | None = None  # 플랫폼이 즉시 ID를 주지 않으면 None (에코로 채움)
    error: str = ""


class Health(BaseModel):
    ok: bool
    detail: str = ""
    last_inbound_ms: int = 0


class RoomInfo(BaseModel):
    room_id: str
    name: str
    kind: str = "group"
    member_count: int = 0


InboundSink = Callable[[InboundMessage], Awaitable[Any]]


async def _noop(*_: Any, **__: Any) -> None:
    return None


async def _empty_state() -> dict[str, Any]:
    return {}


async def _empty_cursor() -> str:
    return ""


@dataclass
class ConnectorContext:
    """서비스가 커넥터에 넘기는 저장·보고 통로. 커넥터는 DB를 직접 만지지 않는다."""

    load_cursor: Callable[[], Awaitable[str]] = _empty_cursor
    save_cursor: Callable[[str], Awaitable[None]] = _noop
    load_state: Callable[[], Awaitable[dict[str, Any]]] = _empty_state
    save_state: Callable[[dict[str, Any]], Awaitable[None]] = _noop
    # 상태 문자열: ok | connecting | disabled | unauthorized | error
    report_status: Callable[[str], Awaitable[None]] = _noop
    # (direction, method, endpoint, status_code, latency_ms, summary) — 토큰을 넣지 않는다.
    log_packet: Callable[[str, str, str, int, int, str], Awaitable[None]] = _noop
    extra: dict[str, Any] = field(default_factory=dict)


@runtime_checkable
class Connector(Protocol):
    platform: str
    mode: str  # 'mock' | 'live'

    async def start(self, sink: InboundSink, ctx: ConnectorContext) -> None: ...
    async def stop(self) -> None: ...
    async def list_rooms(self) -> list[RoomInfo]: ...
    async def catch_up(self, room_id: str, after_ext: str) -> list[InboundMessage]: ...
    async def send(self, msg: OutboundMessage) -> SendResult: ...
    async def health(self) -> Health: ...
