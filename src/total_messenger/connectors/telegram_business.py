"""텔레그램 Business 연결 봇 커넥터.

- 수신: getUpdates long polling(timeout=30). offset은 update를 DB에 커밋한 뒤에만 저장한다.
- 발신: sendMessage / sendPhoto / sendDocument에 business_connection_id를 붙인다.
- 봇 토큰은 URL 경로에만 들어간다. 로그·패킷 로그·예외 메시지에는 메서드 이름만 남긴다.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from typing import Any

import httpx

from ..logsafe import protect_library_loggers
from .base import (
    Attachment,
    ConnectorContext,
    Health,
    InboundMessage,
    InboundSink,
    OutboundMessage,
    RoomInfo,
    SendResult,
)

PLATFORM = "telegram"
API_BASE = "https://api.telegram.org"
TOKEN_RE = re.compile(r"\d{5,20}:[A-Za-z0-9_-]{30,64}")
ALLOWED_UPDATES = [
    "business_connection",
    "business_message",
    "edited_business_message",
    "deleted_business_messages",
]
POLL_TIMEOUT_S = 30
MAX_BACKOFF_S = 60
UNAUTHORIZED_BACKOFF_S = 300
STALE_POLL_S = POLL_TIMEOUT_S * 3

log = logging.getLogger(__name__)
protect_library_loggers()


class TelegramError(Exception):
    """API 오류. 메시지에 토큰·URL을 넣지 않는다."""

    def __init__(self, method: str, status: int, description: str, retry_after: int = 0):
        super().__init__(f"{method}: {status} {description}")
        self.method = method
        self.status = status
        self.description = description
        self.retry_after = retry_after


def is_valid_token_format(token: str) -> bool:
    return bool(TOKEN_RE.fullmatch(token or ""))


class TelegramApi:
    def __init__(self, token: str, transport: httpx.AsyncBaseTransport | None = None) -> None:
        if not is_valid_token_format(token):
            raise ValueError("invalid bot token format")
        self.__token = token
        self._client = httpx.AsyncClient(
            base_url=API_BASE,
            follow_redirects=False,
            timeout=httpx.Timeout(10.0, read=POLL_TIMEOUT_S + 15),
            transport=transport,
        )

    def __repr__(self) -> str:
        return "TelegramApi(<token hidden>)"

    async def call(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        files: dict[str, tuple[str, bytes]] | None = None,
    ) -> Any:
        url = f"/bot{self.__token}/{method}"
        try:
            if files:
                data = {
                    k: (json.dumps(v) if isinstance(v, (dict, list)) else str(v))
                    for k, v in (params or {}).items()
                }
                resp = await self._client.post(url, data=data, files=files)
            else:
                resp = await self._client.post(url, json=params or {})
        except httpx.HTTPError as exc:
            # httpx 예외 문자열에는 URL(토큰 포함)이 들어갈 수 있어 종류만 남긴다.
            raise TelegramError(method, 0, type(exc).__name__) from None
        try:
            payload = resp.json()
        except ValueError:
            raise TelegramError(method, resp.status_code, "non-json response") from None
        if resp.status_code != 200 or not payload.get("ok"):
            params_ = payload.get("parameters") or {}
            raise TelegramError(
                method,
                resp.status_code,
                str(payload.get("description", ""))[:200],
                int(params_.get("retry_after", 0) or 0),
            )
        return payload["result"]

    async def aclose(self) -> None:
        await self._client.aclose()


def _display_name(obj: dict[str, Any]) -> str:
    if obj.get("title"):
        return str(obj["title"])
    name = " ".join(p for p in (obj.get("first_name"), obj.get("last_name")) if p)
    return name or (f"@{obj['username']}" if obj.get("username") else str(obj.get("id", "")))


def _media_placeholder(msg: dict[str, Any]) -> tuple[str, list[Attachment]]:
    if msg.get("photo"):
        size = max(msg["photo"], key=lambda p: p.get("file_size", 0))
        return "photo", [
            Attachment(name="photo.jpg", mime="image/jpeg", size=size.get("file_size", 0))
        ]
    if doc := msg.get("document"):
        return "file", [
            Attachment(
                name=str(doc.get("file_name", "file")),
                mime="application/octet-stream",
                size=int(doc.get("file_size", 0) or 0),
            )
        ]
    for kind in ("video", "voice", "audio", "sticker", "animation", "video_note"):
        if kind in msg:
            return kind, []
    return "text", []


class TelegramBusinessConnector:
    platform = PLATFORM
    mode = "live"

    def __init__(
        self,
        token: str,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        poll_timeout: int = POLL_TIMEOUT_S,
        sleep=asyncio.sleep,
    ) -> None:
        self._api = TelegramApi(token, transport)
        self._poll_timeout = poll_timeout
        self._sleep = sleep
        self._sink: InboundSink | None = None
        self._ctx = ConnectorContext()
        self._task: asyncio.Task[None] | None = None
        self._state: dict[str, Any] = {}
        self._status = "connecting"
        self._last_poll_ok = 0.0
        self._last_inbound_ms = 0
        self.bot: dict[str, Any] = {}

    def __repr__(self) -> str:
        return "TelegramBusinessConnector(<token hidden>)"

    # ── 수명 주기 ───────────────────────────────────────────
    async def start(self, sink: InboundSink, ctx: ConnectorContext) -> None:
        self._sink = sink
        self._ctx = ctx
        self._state = await ctx.load_state()
        self._task = asyncio.get_running_loop().create_task(self._run())

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None
        await self._api.aclose()

    async def list_rooms(self) -> list[RoomInfo]:
        return []

    async def catch_up(self, room_id: str, after_ext: str) -> list[InboundMessage]:
        # 텔레그램은 받지 않은 update를 24시간 보관하므로 polling이 곧 catch-up이다.
        return []

    async def health(self) -> Health:
        fresh = time.monotonic() - self._last_poll_ok < STALE_POLL_S
        ok = self._status == "ok" and fresh
        detail = self._status if fresh or self._status != "ok" else "poll stale"
        return Health(ok=ok, detail=detail, last_inbound_ms=self._last_inbound_ms)

    async def get_me(self) -> dict[str, Any]:
        self.bot = await self._api.call("getMe")
        return self.bot

    # ── 수신 ────────────────────────────────────────────────
    async def _set_status(self, status: str) -> None:
        if status != self._status:
            self._status = status
            await self._ctx.report_status(status)

    async def _run(self) -> None:
        backoff = 1.0
        try:
            await self.get_me()
        except TelegramError as exc:
            await self._handle_error(exc, 0)
        while True:
            try:
                await self._poll_once()
                backoff = 1.0
            except asyncio.CancelledError:
                raise
            except TelegramError as exc:
                backoff = await self._handle_error(exc, backoff)
            except Exception as exc:  # noqa: BLE001 - 루프가 죽지 않게 한다
                log.warning("telegram poll error: %s", type(exc).__name__)
                await self._set_status("error")
                await self._sleep(backoff)
                backoff = min(backoff * 2, MAX_BACKOFF_S)

    async def _handle_error(self, exc: TelegramError, backoff: float) -> float:
        log.warning("telegram %s failed: status=%s", exc.method, exc.status)
        await self._ctx.log_packet(
            "tg_poll", "POST", exc.method, exc.status or 599, 0, exc.description[:120]
        )
        if exc.status == 401:
            await self._set_status("unauthorized")
            await self._sleep(UNAUTHORIZED_BACKOFF_S)
            return 1.0
        if exc.status == 409:
            # 웹훅이 설정돼 있거나 다른 곳에서 같은 봇을 polling 중
            await self._set_status("error")
        elif self._status == "ok":
            await self._set_status("error")
        wait = exc.retry_after or backoff
        await self._sleep(wait)
        return min(max(backoff, 1.0) * 2, MAX_BACKOFF_S)

    async def _poll_once(self) -> None:
        cursor = await self._ctx.load_cursor()
        params: dict[str, Any] = {
            "timeout": self._poll_timeout,
            "allowed_updates": ALLOWED_UPDATES,
        }
        if cursor.isdigit():
            params["offset"] = int(cursor)
        started = time.monotonic()
        updates = await self._api.call("getUpdates", params)
        self._last_poll_ok = time.monotonic()
        if self._status in ("connecting", "error"):
            await self._set_status("disabled" if self._is_disabled() else "ok")
        if updates:
            await self._ctx.log_packet(
                "tg_poll",
                "POST",
                "getUpdates",
                200,
                int((time.monotonic() - started) * 1000),
                f"updates={len(updates)}",
            )
        for update in updates:
            try:
                await self._handle_update(update)
            except Exception as exc:  # noqa: BLE001 - 한 건이 막아도 다음으로 진행
                log.warning(
                    "telegram update %s skipped: %s", update.get("update_id"), type(exc).__name__
                )
            # 저장(커밋)이 끝난 뒤에만 offset을 올린다. 그 전에 죽으면 같은 update를 다시 받고
            # DB UNIQUE 제약이 중복을 막는다.
            await self._ctx.save_cursor(str(int(update["update_id"]) + 1))

    def _is_disabled(self) -> bool:
        conn = self._state.get("connection")
        return bool(conn) and not conn.get("is_enabled", False)

    async def _handle_update(self, update: dict[str, Any]) -> None:
        if conn := update.get("business_connection"):
            rights = conn.get("rights") or {}
            self._state["connection"] = {
                "id": conn["id"],
                "user_id": conn.get("user", {}).get("id"),
                "user_name": _display_name(conn.get("user", {})),
                "is_enabled": bool(conn.get("is_enabled")),
                "can_reply": bool(rights.get("can_reply", conn.get("can_reply", False))),
            }
            await self._ctx.save_state(self._state)
            await self._set_status("ok" if conn.get("is_enabled") else "disabled")
            return
        if msg := update.get("business_message"):
            await self._ingest(msg, edited=False)
        elif msg := update.get("edited_business_message"):
            await self._ingest(msg, edited=True)
        # deleted_business_messages: 허브는 받은 기록을 지우지 않는다(감사 목적).

    async def _ingest(self, msg: dict[str, Any], edited: bool) -> None:
        assert self._sink is not None
        chat = msg.get("chat") or {}
        sender = msg.get("from") or {}
        owner_id = (self._state.get("connection") or {}).get("user_id")
        if owner_id is not None:
            is_mine = sender.get("id") == owner_id
        else:
            # 연결 정보를 아직 모르면: 개인 대화에서 보낸 사람이 상대가 아니면 내가 보낸 것
            is_mine = chat.get("type") == "private" and sender.get("id") != chat.get("id")
        conn_id = msg.get("business_connection_id")
        if conn_id and (self._state.get("connection") or {}).get("id") != conn_id:
            # 연결 update를 놓쳤어도 메시지에 든 연결 ID로 발신할 수 있게 기억한다.
            self._state.setdefault("connection", {"is_enabled": True, "can_reply": True})
            self._state["connection"]["id"] = conn_id
            await self._ctx.save_state(self._state)
        msg_type, attachments = _media_placeholder(msg)
        body = msg.get("text") or msg.get("caption") or ""
        if not body and msg_type != "text":
            body = f"[{msg_type}]"
        self._last_inbound_ms = int(time.time() * 1000)
        await self._sink(
            InboundMessage(
                platform=PLATFORM,
                room_id=str(chat.get("id")),
                room_name=_display_name(chat),
                room_kind="direct" if chat.get("type") == "private" else "group",
                external_id=str(msg["message_id"]),
                direction="out" if is_mine else "in",
                sender_id=str(sender.get("id", "")),
                sender_name="나" if is_mine else _display_name(sender),
                msg_type=msg_type,
                body=body,
                attachments=attachments,
                msg_ms=int(msg.get("edit_date") or msg.get("date") or time.time()) * 1000,
                edited=edited,
            )
        )

    # ── 발신 ────────────────────────────────────────────────
    async def send(self, msg: OutboundMessage) -> SendResult:
        conn = self._state.get("connection") or {}
        if not conn.get("id"):
            return SendResult(ok=False, error="Business 연결이 아직 없습니다")
        if not conn.get("is_enabled", True):
            return SendResult(ok=False, error="Business 연결이 꺼져 있습니다")
        base = {"business_connection_id": conn["id"], "chat_id": msg.room_id}
        started = time.monotonic()
        last_id: str | None = None
        method = "sendMessage"
        try:
            if not msg.attachments:
                result = await self._api.call(method, {**base, "text": msg.body})
                last_id = str(result["message_id"])
            for i, att in enumerate(msg.attachments):
                is_photo = att.mime.startswith("image/") and att.size <= 10 * 1024 * 1024
                method = "sendPhoto" if is_photo else "sendDocument"
                field = "photo" if is_photo else "document"
                params = dict(base)
                if i == 0 and msg.body:
                    params["caption"] = msg.body[:1024]
                result = await self._api.call(
                    method, params, files={field: (att.name, msg.files[i])}
                )
                last_id = str(result["message_id"])
        except TelegramError as exc:
            await self._ctx.log_packet(
                "tg_send",
                "POST",
                method,
                exc.status or 599,
                int((time.monotonic() - started) * 1000),
                exc.description[:120],
            )
            return SendResult(ok=False, error=exc.description[:200] or f"HTTP {exc.status}")
        await self._ctx.log_packet(
            "tg_send",
            "POST",
            method,
            200,
            int((time.monotonic() - started) * 1000),
            f"chat={msg.room_id} files={len(msg.attachments)}",
        )
        return SendResult(ok=True, external_id=last_id)


async def validate_token(token: str, transport: httpx.AsyncBaseTransport | None = None) -> dict:
    """getMe로 토큰을 확인한다. 실패하면 TelegramError(401 등) 또는 ValueError(형식)."""
    api = TelegramApi(token, transport)
    try:
        return await api.call("getMe")
    finally:
        await api.aclose()
