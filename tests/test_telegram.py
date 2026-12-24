import asyncio
import json
import logging
import secrets
import time
import uuid

import httpx
import pytest
from starlette.testclient import TestClient

from tests.test_app import BASE, _messages, _wait_for, unlock
from total_messenger.app import create_app
from total_messenger.config import Settings
from total_messenger.kms import StaticProtector

OWNER_ID = 777
PEER_ID = 4242
CONN_ID = "bc-test-1"


def fake_token() -> str:
    # 실행할 때마다 만드는 가짜 토큰. 실제 토큰을 테스트에 두지 않는다.
    return f"{secrets.randbelow(10**9) + 10**8}:" + secrets.token_urlsafe(32)[:35]


class FakeTelegram:
    def __init__(self, token: str) -> None:
        self.token = token
        self.updates: list[dict] = []
        self.next_update = 1
        self.next_message = 5000
        self.sent: list[tuple[str, dict | bytes]] = []
        self.reject_send = ""

    def push(self, kind: str, obj: dict) -> int:
        uid = self.next_update
        self.updates.append({"update_id": uid, kind: obj})
        self.next_update += 1
        return uid

    def connection(self, enabled: bool = True) -> int:
        return self.push(
            "business_connection",
            {
                "id": CONN_ID,
                "user": {"id": OWNER_ID, "first_name": "나"},
                "user_chat_id": OWNER_ID,
                "date": int(time.time()),
                "rights": {"can_reply": True},
                "is_enabled": enabled,
            },
        )

    def message(self, text: str, from_id: int = PEER_ID, kind="business_message", mid=None):
        self.next_message += 1
        return self.push(
            kind,
            {
                "message_id": mid or self.next_message,
                "business_connection_id": CONN_ID,
                "from": {"id": from_id, "first_name": "Bob"},
                "chat": {"id": PEER_ID, "type": "private", "first_name": "Bob"},
                "date": int(time.time()),
                "text": text,
            },
        )

    @staticmethod
    def _ok(result):
        return httpx.Response(200, json={"ok": True, "result": result})

    async def handler(self, request: httpx.Request) -> httpx.Response:
        _, bot, method = request.url.path.split("/")
        if bot != f"bot{self.token}":
            return httpx.Response(
                401, json={"ok": False, "error_code": 401, "description": "Unauthorized"}
            )
        ctype = request.headers.get("content-type", "")
        body = json.loads(request.content or b"{}") if "json" in ctype else request.content
        if method == "getMe":
            return self._ok({"id": 1, "is_bot": True, "username": "hub_test_bot",
                             "can_connect_to_business": True})  # fmt: skip
        if method == "getUpdates":
            offset = body.get("offset", 0)
            assert body["allowed_updates"][0] == "business_connection"
            pending = [u for u in self.updates if u["update_id"] >= offset]
            if not pending:
                await asyncio.sleep(0.02)
            return self._ok(pending)
        if method in ("sendMessage", "sendPhoto", "sendDocument"):
            if self.reject_send:
                return httpx.Response(
                    400, json={"ok": False, "error_code": 400, "description": self.reject_send}
                )
            self.sent.append((method, body))
            self.next_message += 1
            return self._ok({"message_id": self.next_message})
        return httpx.Response(404, json={"ok": False, "description": "not found"})


@pytest.fixture
def tg(tmp_path):
    token = fake_token()
    fake = FakeTelegram(token)
    settings = Settings(
        data_dir=tmp_path,
        key_protector=StaticProtector(),
        mock_ambient_interval=None,
        telegram_transport=httpx.MockTransport(fake.handler),
    )
    return token, fake, settings


def _configure(c, token):
    r = c.post("/api/settings/telegram", json={"token": token})
    assert r.status_code == 200, r.text
    return r.json()["telegram"]


def _room_msgs(c):
    return _messages(c, "telegram", str(PEER_ID))


def test_rejects_bad_tokens(tg):
    _token, _fake, settings = tg
    with TestClient(create_app(settings), base_url=BASE) as c:
        unlock(c)
        r = c.post("/api/settings/telegram", json={"token": "not-a-token"})
        assert r.json()["error"] == "token_format"
        r = c.post("/api/settings/telegram", json={"token": fake_token()})  # 형식은 맞지만 다른 봇
        assert r.json()["error"] == "token_rejected"
        assert c.get("/api/settings").json()["telegram"]["mode"] == "mock"


def test_receive_send_and_restart_without_loss_or_dup(tg, caplog):
    token, fake, settings = tg
    caplog.set_level(logging.DEBUG)
    fake.connection()
    with TestClient(create_app(settings), base_url=BASE) as c:
        unlock(c)
        view = _configure(c, token)
        assert view["mode"] == "live" and view["configured"]

        # 수신: 5초 안에 표시
        started = time.monotonic()
        fake.message("안녕하세요 허브")
        _wait_for(lambda: any(m["body"] == "안녕하세요 허브" for m in _room_msgs(c)), 5)
        assert time.monotonic() - started < 5
        view = c.get("/api/settings").json()["telegram"]
        assert view["status"] == "ok"
        assert view["connection"] == {
            "connected": True, "enabled": True, "can_reply": True, "user_name": "나"
        }  # fmt: skip

        # 발신: business_connection_id를 붙이고 message_id를 바로 external_id로
        r = c.post(
            "/api/chat/send",
            json={"platform": "telegram", "room_id": str(PEER_ID), "body": "답장입니다",
                  "client_ref": str(uuid.uuid4())},
        )  # fmt: skip
        msg = r.json()["message"]
        assert (msg["state"], msg["external_id"]) == ("delivered", str(fake.next_message))
        method, body = fake.sent[-1]
        assert method == "sendMessage"
        assert body == {"business_connection_id": CONN_ID, "chat_id": str(PEER_ID),
                        "text": "답장입니다"}  # fmt: skip

        # 내가 폰에서 보낸 메시지는 out으로
        fake.message("폰에서 보냄", from_id=OWNER_ID)
        _wait_for(lambda: any(m["body"] == "폰에서 보냄" for m in _room_msgs(c)))
        mine = next(m for m in _room_msgs(c) if m["body"] == "폰에서 보냄")
        assert mine["direction"] == "out"
        count_before = len(_room_msgs(c))

    # 강제 종료 흉내: offset을 커밋 전 값으로 되돌린 뒤 재시작 → 같은 update를 다시 받아도 중복 0
    import sqlite3

    db = sqlite3.connect(settings.db_path)
    db.execute("UPDATE connectors SET cursor = '1' WHERE platform = 'telegram'")
    db.commit()
    db.close()
    fake.message("꺼진 동안 온 메시지")
    with TestClient(create_app(settings), base_url=BASE) as c:
        unlock(c)
        assert c.get("/api/settings").json()["telegram"]["mode"] == "live"  # 금고에서 토큰 복원
        _wait_for(lambda: any(m["body"] == "꺼진 동안 온 메시지" for m in _room_msgs(c)))
        msgs = _room_msgs(c)
        assert len(msgs) == count_before + 1
        assert len({m["external_id"] for m in msgs}) == len(msgs)
        packets = c.get("/api/chat/packets").json()["packets"]

    # 토큰 문자열 0건: 로그, 패킷 로그, 대화 DB, 금고 파일(평문)
    assert token not in caplog.text
    assert token.split(":")[1] not in caplog.text
    assert all(token not in json.dumps(p) for p in packets)
    assert any(p["endpoint"] == "sendMessage" for p in packets)
    for path in settings.data_dir.glob("*.db*"):
        assert token.encode() not in path.read_bytes(), path.name


def test_disabled_connection_blocks_send(tg):
    token, fake, settings = tg
    fake.connection(enabled=False)
    fake.message("연결 끊기 전 메시지")
    with TestClient(create_app(settings), base_url=BASE) as c:
        unlock(c)
        _configure(c, token)
        _wait_for(lambda: c.get("/api/settings").json()["telegram"]["status"] == "disabled")
        _wait_for(lambda: _room_msgs(c))
        r = c.post(
            "/api/chat/send",
            json={"platform": "telegram", "room_id": str(PEER_ID), "body": "보내기",
                  "client_ref": str(uuid.uuid4())},
        )  # fmt: skip
        assert r.json()["message"]["state"] == "failed"
        assert fake.sent == []


def test_send_error_is_recorded_without_token(tg):
    token, fake, settings = tg
    fake.connection()
    fake.message("hi")
    fake.reject_send = "Bad Request: BUSINESS_PEER_USAGE_MISSING"
    with TestClient(create_app(settings), base_url=BASE) as c:
        unlock(c)
        _configure(c, token)
        _wait_for(lambda: _room_msgs(c))
        r = c.post(
            "/api/chat/send",
            json={"platform": "telegram", "room_id": str(PEER_ID), "body": "늦은 답장",
                  "client_ref": str(uuid.uuid4())},
        )  # fmt: skip
        assert r.json()["message"]["state"] == "failed"
        packets = c.get("/api/chat/packets").json()["packets"]
        err = next(p for p in packets if p["direction"] == "tg_send")
        assert err["status_code"] == 400 and "BUSINESS_PEER_USAGE_MISSING" in err["summary"]


def test_attachment_uses_send_document(tg):
    token, fake, settings = tg
    fake.connection()
    fake.message("파일 주세요")
    with TestClient(create_app(settings), base_url=BASE) as c:
        unlock(c)
        _configure(c, token)
        _wait_for(lambda: _room_msgs(c))
        data = {"platform": "telegram", "room_id": str(PEER_ID), "body": "여기요",
                "client_ref": str(uuid.uuid4())}  # fmt: skip
        files = [("files", ("report.pdf", b"%PDF-1.4 fake", "application/pdf"))]
        msg = c.post("/api/chat/send", data=data, files=files).json()["message"]
        assert msg["state"] == "delivered"
        method, raw = fake.sent[-1]
        assert method == "sendDocument"
        assert CONN_ID.encode() in raw and b"%PDF-1.4 fake" in raw and "여기요".encode() in raw


def test_edited_message_updates_body(tg):
    token, fake, settings = tg
    fake.connection()
    fake.message("오타있는 문장", mid=91)
    with TestClient(create_app(settings), base_url=BASE) as c:
        unlock(c)
        _configure(c, token)
        _wait_for(lambda: _room_msgs(c))
        fake.message("고친 문장", kind="edited_business_message", mid=91)
        _wait_for(lambda: _room_msgs(c)[-1]["body"] == "고친 문장")
        assert len(_room_msgs(c)) == 1


def test_clear_returns_to_mock(tg):
    token, _fake, settings = tg
    with TestClient(create_app(settings), base_url=BASE) as c:
        unlock(c)
        _configure(c, token)
        view = c.post("/api/settings/telegram/clear", json={}).json()["telegram"]
        assert (view["mode"], view["configured"]) == ("mock", False)


def _room_ids(c):
    return {(r["platform"], r["room_id"]) for r in c.get("/api/chat/bootstrap").json()["rooms"]}


def test_live_connector_removes_mock_rooms(tg):
    token, fake, settings = tg
    fake.connection()
    fake.message("진짜 메시지")
    with TestClient(create_app(settings), base_url=BASE) as c:
        unlock(c)
        before = _room_ids(c)
        assert ("telegram", "t-1001") in before and ("telegram", "t-1002") in before
        _configure(c, token)
        _wait_for(lambda: ("telegram", str(PEER_ID)) in _room_ids(c))
        after = _room_ids(c)
        assert not {r for r in after if r[0] == "telegram" and r[1].startswith("t-")}
        assert {r for r in after if r[0] == "kakao"} == {r for r in before if r[0] == "kakao"}
        # 가짜 방의 메시지도 함께 지워진다(CASCADE)
        assert _messages(c, "telegram", "t-1001") == []

    # 재시작 때도 정리(예: 예전 버전에서 남은 가짜 방)
    import sqlite3

    db = sqlite3.connect(settings.db_path)
    db.execute("INSERT INTO rooms (platform, room_id, name) VALUES ('telegram', 't-1001', 'Alice')")
    db.commit()
    db.close()
    with TestClient(create_app(settings), base_url=BASE) as c:
        unlock(c)
        assert ("telegram", "t-1001") not in _room_ids(c)
        assert ("telegram", str(PEER_ID)) in _room_ids(c)  # 실제 방은 그대로
