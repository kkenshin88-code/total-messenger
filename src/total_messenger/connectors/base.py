"""Connector 프로토콜과 공통 모델. 서비스 계층은 이 모듈만 안다."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Literal, Protocol, runtime_checkable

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


class OutboundMessage(BaseModel):
    platform: str
    room_id: str
    client_ref: str
    body: str = ""
    attachments: list[Attachment] = []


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


InboundSink = Callable[[InboundMessage], Awaitable[None]]


@runtime_checkable
class Connector(Protocol):
    platform: str
    mode: str  # 'mock' | 'live'

    async def start(self, sink: InboundSink) -> None: ...
    async def stop(self) -> None: ...
    async def list_rooms(self) -> list[RoomInfo]: ...
    async def catch_up(self, room_id: str, after_ext: str) -> list[InboundMessage]: ...
    async def send(self, msg: OutboundMessage) -> SendResult: ...
    async def health(self) -> Health: ...
