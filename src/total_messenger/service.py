"""허브 서비스: 수신 저장, 에코 매칭, catch-up, 발신, SSE 발행.

이 모듈은 플랫폼 이름을 모른다. 플랫폼별 동작은 Connector 구현이 맡는다.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path, PurePath
from typing import Any, TypeVar

from .connectors.base import (
    Attachment,
    Connector,
    ConnectorContext,
    InboundMessage,
    OutboundMessage,
)
from .events import EventBus
from .logsafe import mask_secrets
from .pii import find_pii
from .store import Store, now_ms

log = logging.getLogger(__name__)
T = TypeVar("T")

MAX_BODY_CHARS = 10_000
BLOCKED_EXTS = {
    ".exe", ".msi", ".lnk", ".url", ".hta", ".js", ".vbs", ".ps1",
    ".bat", ".cmd", ".scr", ".iso", ".img", ".vhd",
}  # fmt: skip
# 브라우저에 그대로 보여도 되는 형식만 MIME을 붙인다. SVG·HTML 등은 octet-stream.
SAFE_IMAGE_MIME = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
}


class ServiceError(Exception):
    status = 400
    code = "bad_request"

    def __init__(self, message: str = "", **extra: Any) -> None:
        super().__init__(message or self.code)
        self.extra = extra


class NotFound(ServiceError):
    status, code = 404, "not_found"


class PiiDetected(ServiceError):
    status, code = 422, "pii_detected"


class InvalidInput(ServiceError):
    status, code = 400, "invalid_input"


@dataclass
class Upload:
    name: str
    data: bytes


def safe_filename(name: str) -> str:
    """경로·제어문자를 없애고, 실행 가능한 확장자면 끝에 .blocked를 붙인다."""
    name = unicodedata.normalize("NFC", PurePath(name.replace("\\", "/")).name)
    name = re.sub(r"[\x00-\x1f\x7f\"<>:|?*]", "_", name).strip(" .") or "file"
    if len(name) > 120:
        stem, dot, ext = name.rpartition(".")
        name = (stem[:110] + dot + ext[:9]) if dot else name[:120]
    if PurePath(name).suffix.lower() in BLOCKED_EXTS:
        name += ".blocked"
    return name


def mime_for(name: str) -> str:
    return SAFE_IMAGE_MIME.get(PurePath(name).suffix.lower(), "application/octet-stream")


class HubService:
    def __init__(
        self,
        store: Store,
        connectors: list[Connector],
        media_dir: Path,
        bus: EventBus,
    ) -> None:
        self.store = store
        self.connectors = {c.platform: c for c in connectors}
        self.media_dir = media_dir
        self.bus = bus

    async def _db(self, fn: Callable[..., T], *args: Any, **kw: Any) -> T:
        return await asyncio.to_thread(fn, *args, **kw)

    # ── 수명 주기 ───────────────────────────────────────────
    async def start(self) -> None:
        self.media_dir.mkdir(parents=True, exist_ok=True)
        for platform in list(self.connectors):
            await self._start_connector(platform)

    async def _start_connector(self, platform: str) -> None:
        conn = self.connectors[platform]
        await self._db(self.store.ensure_connector, platform, conn.mode)
        for room in await conn.list_rooms():
            await self._db(
                self.store.upsert_room,
                platform,
                room.room_id,
                room.name,
                "derived",
                room.kind,
                room.member_count,
            )
        await self._set_status(platform, "connecting")
        await conn.start(self.ingest, self._context(platform))
        await self.catch_up(platform)
        if conn.mode == "mock":
            await self._set_status(platform, "ok")

    async def stop(self) -> None:
        for conn in self.connectors.values():
            await conn.stop()

    async def replace_connector(self, new: Connector, reset_state: bool = True) -> None:
        """커넥터를 바꿔 끼운다(예: 텔레그램 Mock → 실제 봇). 이전 커넥터는 멈춘다."""
        old = self.connectors.get(new.platform)
        if old is not None:
            await old.stop()
        self.connectors[new.platform] = new
        if reset_state:
            await self._db(self.store.ensure_connector, new.platform, new.mode)
            await self._db(self.store.reset_connector, new.platform, new.mode)
        await self._start_connector(new.platform)

    async def purge_rooms(self, platform: str, room_ids: list[str]) -> list[str]:
        """방을 지우고 화면에 알린다. 지운 room_id 목록."""
        removed = await self._db(self.store.delete_rooms, platform, room_ids)
        for room_id in removed:
            await self.bus.publish("room_removed", {"platform": platform, "room_id": room_id})
        return removed

    def _context(self, platform: str) -> ConnectorContext:
        async def load_cursor() -> str:
            return await self._db(self.store.get_cursor, platform)

        async def save_cursor(cursor: str) -> None:
            await self._db(self.store.set_cursor, platform, cursor)

        async def load_state() -> dict[str, Any]:
            return await self._db(self.store.get_connector_state, platform)

        async def save_state(state: dict[str, Any]) -> None:
            await self._db(self.store.set_connector_state, platform, state)

        async def report_status(status: str) -> None:
            await self._set_status(platform, status)

        async def log_packet(
            direction: str, method: str, endpoint: str, code: int, latency: int, summary: str
        ) -> None:
            await self._db(
                self.store.add_packet_log,
                direction,
                method,
                mask_secrets(endpoint),
                code,
                latency,
                mask_secrets(summary),
            )

        return ConnectorContext(
            load_cursor=load_cursor,
            save_cursor=save_cursor,
            load_state=load_state,
            save_state=save_state,
            report_status=report_status,
            log_packet=log_packet,
        )

    async def _set_status(self, platform: str, status: str) -> None:
        await self._db(self.store.set_connector_status, platform, status)
        conn = self.connectors.get(platform)
        await self.bus.publish(
            "connector",
            {"platform": platform, "mode": conn.mode if conn else "", "last_status": status},
        )

    async def catch_up(self, platform: str) -> int:
        conn = self.connectors[platform]
        added = 0
        for room in await self._db(self.store.list_rooms):
            if room["platform"] != platform:
                continue
            for msg in await conn.catch_up(room["room_id"], room["last_seen_ext"]):
                added += int(await self.ingest(msg))
        return added

    # ── 수신 ────────────────────────────────────────────────
    async def ingest(self, msg: InboundMessage) -> bool:
        """외부 메시지를 저장하고 발행한다. 새로 저장했거나 에코를 맞췄으면 True."""
        if msg.platform not in self.connectors:
            raise InvalidInput("unknown platform")
        if msg.direction == "out":
            matched = await self._db(
                self.store.match_echo,
                msg.platform,
                msg.room_id,
                msg.body,
                msg.msg_ms,
                msg.external_id,
            )
            if matched is not None:
                await self._publish_message(matched)
                return True
        if msg.edited:
            edited = await self._db(
                self.store.update_message_body,
                msg.platform,
                msg.room_id,
                msg.external_id,
                msg.body,
            )
            if edited is not None:
                await self._publish_message(edited)
                return True
            # 원본을 모르면 새 메시지로 저장한다.
        data = msg.model_dump(exclude={"edited"})
        data["attachments"] = [a.model_dump() for a in msg.attachments]
        new_id = await self._db(self.store.insert_message, data)
        if new_id is None:
            return False
        await self._publish_message(new_id, room=True)
        return True

    # ── 발신 ────────────────────────────────────────────────
    async def send(
        self,
        platform: str,
        room_id: str,
        body: str,
        client_ref: str,
        uploads: list[Upload] | None = None,
        force: bool = False,
    ) -> dict[str, Any]:
        uploads = uploads or []
        conn = self.connectors.get(platform)
        if conn is None or await self._db(self.store.get_room, platform, room_id) is None:
            raise NotFound("room not found")
        if not re.fullmatch(r"[A-Za-z0-9-]{8,64}", client_ref or ""):
            raise InvalidInput("client_ref must be a UUID")
        body = body.strip()
        if len(body) > MAX_BODY_CHARS:
            raise InvalidInput("body too long")
        if not body and not uploads:
            raise InvalidInput("empty message")
        if not force:
            kinds = find_pii(body)
            if kinds:
                raise PiiDetected("PII detected", kinds=kinds)

        attachments = [await self._save_upload(i, u) for i, u in enumerate(uploads)]
        msg_type = (
            "text"
            if not attachments
            else ("photo" if all(a["mime"].startswith("image/") for a in attachments) else "file")
        )
        msg_id, created = await self._db(
            self.store.insert_outbound,
            platform,
            room_id,
            client_ref,
            body,
            [{k: a[k] for k in ("idx", "name", "mime", "size", "sha256")} for a in attachments],
            msg_type,
        )
        if not created:
            # 같은 client_ref 재전송(더블클릭·재연결): 다시 보내지 않는다.
            return await self._message(msg_id)
        for a in attachments:
            await self._db(
                self.store.add_media, msg_id, a["idx"], a["sha256"], a["mime"], a["size"], a["path"]
            )
        await self._publish_message(msg_id, room=True)
        return await self._deliver(conn, msg_id)

    async def retry(self, message_id: int) -> dict[str, Any]:
        msg = await self._db(self.store.get_message, message_id)
        if msg is None or msg["direction"] != "out":
            raise NotFound("message not found")
        if msg["state"] != "failed":
            return msg
        await self._db(self.store.set_pending, message_id)
        await self._publish_message(message_id)
        return await self._deliver(self.connectors[msg["platform"]], message_id)

    async def _deliver(self, conn: Connector, msg_id: int) -> dict[str, Any]:
        msg = await self._message(msg_id)
        started = now_ms()
        try:
            files = [await self._load_media(msg_id, a["idx"]) for a in msg["attachments"]]
            result = await conn.send(
                OutboundMessage(
                    platform=msg["platform"],
                    room_id=msg["room_id"],
                    client_ref=msg["client_ref"],
                    body=msg["body"],
                    attachments=[Attachment(**a) for a in msg["attachments"]],
                    files=files,
                )
            )
            ok, ext, err = result.ok, result.external_id, result.error
        except Exception as exc:  # noqa: BLE001 - 커넥터 오류는 실패로 기록, 자동 재시도 없음
            ok, ext, err = False, None, type(exc).__name__
            log.warning("send failed: %s", mask_secrets(str(exc)))
        await self._db(self.store.mark_send_result, msg_id, ok, ext)
        await self._db(
            self.store.add_packet_log,
            "out_send",
            "POST",
            f"{msg['platform']}:send",
            200 if ok else 502,
            now_ms() - started,
            mask_secrets(
                f"room={msg['room_id']} chars={len(msg['body'])}"
                f" files={len(msg['attachments'])}" + (f" error={err}" if err else "")
            ),
        )
        await self._publish_message(msg_id)
        return await self._message(msg_id)

    async def _save_upload(self, idx: int, up: Upload) -> dict[str, Any]:
        name = safe_filename(up.name)
        sha = hashlib.sha256(up.data).hexdigest()
        rel = f"{sha[:2]}/{sha}"
        path = self.media_dir / rel

        def write() -> None:
            if not path.exists():
                path.parent.mkdir(parents=True, exist_ok=True)
                tmp = path.with_suffix(".part")
                tmp.write_bytes(up.data)
                tmp.replace(path)

        await asyncio.to_thread(write)
        return {
            "idx": idx,
            "name": name,
            "mime": mime_for(name),
            "size": len(up.data),
            "sha256": sha,
            "path": rel,
        }

    async def _load_media(self, msg_id: int, idx: int) -> bytes:
        row = await self._db(self.store.get_media, msg_id, idx)
        path = self.media_path(row["path"]) if row else None
        if path is None:
            raise NotFound("attachment missing")
        return await asyncio.to_thread(path.read_bytes)

    def media_path(self, rel: str) -> Path | None:
        path = (self.media_dir / rel).resolve()
        if not path.is_relative_to(self.media_dir.resolve()) or not path.is_file():
            return None
        return path

    # ── 조회·발행 ───────────────────────────────────────────
    async def _message(self, msg_id: int) -> dict[str, Any]:
        msg = await self._db(self.store.get_message, msg_id)
        if msg is None:
            raise NotFound("message not found")
        return msg

    async def _publish_message(self, msg_id: int, room: bool = False) -> None:
        msg = await self._message(msg_id)
        await self.bus.publish("message", msg)
        if room:
            r = await self._db(self.store.get_room, msg["platform"], msg["room_id"])
            if r:
                await self.bus.publish("room", r)

    async def publish_room(self, platform: str, room_id: str) -> dict[str, Any]:
        r = await self._db(self.store.get_room, platform, room_id)
        if r is None:
            raise NotFound("room not found")
        await self.bus.publish("room", r)
        return r

    async def health(self) -> dict[str, Any]:
        out: dict[str, Any] = {"db_writable": await self._db(self.store.is_writable)}
        conns = {}
        for platform, conn in self.connectors.items():
            try:
                h = await conn.health()
                conns[platform] = {"mode": conn.mode, **h.model_dump()}
            except Exception as exc:  # noqa: BLE001 - 헬스체크 실패도 상태로 보고
                conns[platform] = {"mode": conn.mode, "ok": False, "detail": type(exc).__name__}
        out["connectors"] = conns
        out["ok"] = out["db_writable"] and all(c["ok"] for c in conns.values())
        return out
