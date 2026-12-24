"""카카오톡(Iris) 커넥터. 1단계에서는 웹훅 페이로드 파싱만 둔다.

실제 발신(/reply)·catch-up(/query)은 4단계에서 구현하고, 그때 실제 페이로드를
tests/fixtures/iris/*.json 계약 테스트로 고정한다.
"""

from __future__ import annotations

import json
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from .base import InboundMessage

PLATFORM = "kakao"

# KakaoTalk chat_logs.type → 허브 msg_type. 모르는 타입은 'other'.
_TYPE_MAP = {1: "text", 2: "photo", 3: "video", 5: "audio", 18: "file", 26: "text", 27: "photo"}


class IrisChatLog(BaseModel):
    model_config = ConfigDict(extra="ignore")

    id: str = Field(alias="_id", min_length=1, max_length=40)
    chat_id: str = Field(min_length=1, max_length=40)
    user_id: str = ""
    type: int = 1
    message: str = ""
    created_at: int = 0  # 초 단위
    v: str = "{}"  # JSON 문자열, isMine 포함


class IrisWebhook(BaseModel):
    model_config = ConfigDict(extra="ignore")

    msg: str = ""
    room: str = ""
    sender: str = ""
    json_: IrisChatLog = Field(alias="json")


def parse_webhook(payload: dict[str, Any]) -> InboundMessage:
    hook = IrisWebhook.model_validate(payload)
    log = hook.json_
    try:
        v = json.loads(log.v) if log.v else {}
    except ValueError:
        v = {}
    is_mine = bool(v.get("isMine")) if isinstance(v, dict) else False
    return InboundMessage(
        platform=PLATFORM,
        room_id=log.chat_id,
        room_name=hook.room,
        external_id=log.id,
        direction="out" if is_mine else "in",
        sender_id=log.user_id,
        sender_name="나" if is_mine else hook.sender,
        msg_type=_TYPE_MAP.get(log.type, "other"),
        body=log.message or hook.msg,
        msg_ms=log.created_at * 1000,
    )
