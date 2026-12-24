"""Mock 커넥터: Docker·에뮬레이터·실제 토큰 없이 전 기능을 시연한다.

- 카톡 Mock은 실제 Iris처럼 발신 응답에 ID를 주지 않고, 잠시 뒤 isMine 에코를 보낸다.
- 텔레그램 Mock은 실제 Bot API처럼 발신 즉시 message_id를 돌려준다.
- 본문에 '/fail'이 있으면 발신 실패를 흉내 낸다(재시도 버튼 시연용).
"""

from __future__ import annotations

import asyncio
import itertools
import random
import time

from .base import (
    ConnectorContext,
    Health,
    InboundMessage,
    InboundSink,
    OutboundMessage,
    RoomInfo,
    SendResult,
)

_ROOMS: dict[str, list[tuple[RoomInfo, str]]] = {
    "kakao": [
        (RoomInfo(room_id="k-family", name="우리 가족", kind="group", member_count=4), "엄마"),
        (RoomInfo(room_id="k-team", name="프로젝트 팀", kind="team", member_count=6), "김팀장"),
        (RoomInfo(room_id="k-friend", name="민수", kind="direct", member_count=2), "민수"),
    ],
    "telegram": [
        (RoomInfo(room_id="t-1001", name="Alice", kind="direct", member_count=2), "Alice"),
        (RoomInfo(room_id="t-1002", name="거래처 담당자", kind="direct", member_count=2), "박대리"),
    ],
}

_SEED = [
    "안녕하세요!",
    "오늘 일정 확인 부탁드려요.",
    "사진 잘 받았어요 👍",
]

_AMBIENT = [
    "지금 통화 가능해요?",
    "확인했습니다.",
    "내일 뵐게요.",
    "ㅋㅋㅋ 좋네요",
    "자료 보내드렸어요.",
]


def mock_room_ids(platform: str) -> list[str]:
    return [room.room_id for room, _ in _ROOMS.get(platform, [])]


def _now_ms() -> int:
    return time.time_ns() // 1_000_000


class MockConnector:
    mode = "mock"

    def __init__(
        self,
        platform: str,
        *,
        reply_delay: float = 1.5,
        echo_delay: float = 0.3,
        ambient_interval: float | None = 45.0,
        seed: int | None = None,
    ) -> None:
        if platform not in _ROOMS:
            raise ValueError(f"unknown mock platform: {platform}")
        self.platform = platform
        self._rooms = _ROOMS[platform]
        self._echo_mode = platform == "kakao"
        self._reply_delay = reply_delay
        self._echo_delay = echo_delay
        self._ambient_interval = ambient_interval
        self._rng = random.Random(seed)
        self._ids = itertools.count(int(time.time() * 1000))
        self._sink: InboundSink | None = None
        self._tasks: set[asyncio.Task[None]] = set()
        self._last_inbound_ms = 0

    # ── 수명 주기 ───────────────────────────────────────────
    async def start(self, sink: InboundSink, ctx: ConnectorContext | None = None) -> None:
        self._sink = sink
        base = _now_ms() - 3_600_000
        for r_i, (room, peer) in enumerate(self._rooms):
            for s_i, text in enumerate(_SEED):
                # 고정 external_id라 재시작해도 UNIQUE 제약으로 중복 저장되지 않는다.
                await sink(
                    InboundMessage(
                        platform=self.platform,
                        room_id=room.room_id,
                        room_name=room.name,
                        room_kind=room.kind,
                        external_id=f"seed-{s_i}",
                        sender_id=f"u-{peer}",
                        sender_name=peer,
                        body=text,
                        msg_ms=base + r_i * 60_000 + s_i * 1000,
                    )
                )
        if self._ambient_interval:
            self._spawn(self._ambient_loop())

    async def stop(self) -> None:
        for task in list(self._tasks):
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()

    async def list_rooms(self) -> list[RoomInfo]:
        return [room for room, _ in self._rooms]

    async def catch_up(self, room_id: str, after_ext: str) -> list[InboundMessage]:
        return []

    async def health(self) -> Health:
        return Health(ok=True, detail="mock", last_inbound_ms=self._last_inbound_ms)

    # ── 발신 ────────────────────────────────────────────────
    async def send(self, msg: OutboundMessage) -> SendResult:
        if "/fail" in msg.body:
            return SendResult(ok=False, error="mock: 발신 실패 시뮬레이션")
        ext = f"m{next(self._ids)}"
        if self._echo_mode:
            self._spawn(self._echo(msg, ext))
        self._spawn(self._auto_reply(msg))
        return SendResult(ok=True, external_id=None if self._echo_mode else ext)

    # ── 내부 ────────────────────────────────────────────────
    def _spawn(self, coro) -> None:
        task = asyncio.get_running_loop().create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def _peer(self, room_id: str) -> tuple[RoomInfo, str] | None:
        return next(((r, p) for r, p in self._rooms if r.room_id == room_id), None)

    async def _emit(self, room_id: str, body: str, direction: str = "in", ext: str = "") -> None:
        found = self._peer(room_id)
        if found is None or self._sink is None:
            return
        room, peer = found
        self._last_inbound_ms = _now_ms()
        await self._sink(
            InboundMessage(
                platform=self.platform,
                room_id=room.room_id,
                room_name=room.name,
                room_kind=room.kind,
                external_id=ext or f"m{next(self._ids)}",
                direction=direction,  # type: ignore[arg-type]
                sender_id="me" if direction == "out" else f"u-{peer}",
                sender_name="나" if direction == "out" else peer,
                body=body,
                msg_ms=_now_ms(),
            )
        )

    async def _echo(self, msg: OutboundMessage, ext: str) -> None:
        await asyncio.sleep(self._echo_delay)
        await self._emit(msg.room_id, msg.body, direction="out", ext=ext)

    async def _auto_reply(self, msg: OutboundMessage) -> None:
        await asyncio.sleep(self._reply_delay)
        if msg.attachments:
            text = f"파일 {len(msg.attachments)}개 잘 받았어요."
        else:
            text = f"[자동응답] 받았어요: {msg.body[:30]}"
        await self._emit(msg.room_id, text)

    async def _ambient_loop(self) -> None:
        assert self._ambient_interval
        while True:
            await asyncio.sleep(self._ambient_interval * self._rng.uniform(0.6, 1.4))
            room, _ = self._rng.choice(self._rooms)
            await self._emit(room.room_id, self._rng.choice(_AMBIENT))
