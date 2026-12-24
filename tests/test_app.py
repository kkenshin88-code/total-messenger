import json
import time
import uuid

import pytest
from starlette.testclient import TestClient

from total_messenger.app import create_app
from total_messenger.config import Settings
from total_messenger.kms import StaticProtector
from total_messenger.security import sign_webhook

BASE = "http://127.0.0.1:8787"
ORIGIN = {"origin": BASE}
SECRET = b"test-webhook-secret"  # 테스트 전용 값


@pytest.fixture
def client(tmp_path):
    settings = Settings(
        data_dir=tmp_path,
        iris_secret=SECRET,
        key_protector=StaticProtector(),
        mock_reply_delay=0.05,
        mock_echo_delay=0.02,
        mock_ambient_interval=None,
    )
    with TestClient(create_app(settings), base_url=BASE) as c:
        unlock(c)
        yield c


def unlock(c, pin="2468"):
    assert c.get("/market/chat").status_code == 200  # 세션 쿠키 발급
    auth = c.get("/api/auth/state").json()
    c.headers.update({**ORIGIN, "x-csrf-token": auth["csrf"]})
    path = "/api/auth/unlock" if auth["pin_set"] else "/api/auth/setup"
    assert c.post(path, json={"pin": pin}).status_code == 200


def _wait_for(fn, timeout=3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = fn()
        if result:
            return result
        time.sleep(0.02)
    raise AssertionError("timed out")


def _messages(client, platform, room):
    return client.get(f"/api/chat/rooms/{platform}/{room}/messages").json()["messages"]


def _send(client, platform="telegram", room="t-1001", body="안녕하세요", **extra):
    payload = {
        "platform": platform,
        "room_id": room,
        "body": body,
        "client_ref": str(uuid.uuid4()),
    }
    payload.update(extra)
    return client.post("/api/chat/send", json=payload)


def _iris_payload(ext="900001", body="웹훅 메시지", mine=False):
    return {
        "msg": body,
        "room": "가족방",
        "sender": "엄마",
        "json": {
            "_id": ext,
            "chat_id": "k-family",
            "user_id": "42",
            "type": 1,
            "message": body,
            "created_at": int(time.time()),
            "v": json.dumps({"isMine": mine}),
        },
    }


def _post_webhook(client, payload, secret=SECRET, ts=None, sign=True):
    body = json.dumps(payload).encode()
    ts = str(int(time.time()) if ts is None else ts)
    headers = {"content-type": "application/json", "x-iris-timestamp": ts}
    if sign:
        headers["x-iris-signature"] = sign_webhook(secret, ts, body)
    return client.post("/api/webhooks/iris", content=body, headers=headers)


# ── 완료 기준 ────────────────────────────────────────────────


def test_bootstrap_shows_five_mock_rooms(client):
    boot = client.get("/api/chat/bootstrap").json()
    assert len(boot["rooms"]) == 5
    assert {c["platform"]: c["mode"] for c in boot["connectors"]} == {
        "kakao": "mock",
        "telegram": "mock",
    }
    assert len(_messages(client, "kakao", "k-family")) == 3  # 시드 메시지


def test_telegram_send_and_auto_reply(client):
    r = _send(client)
    assert r.status_code == 200
    msg = r.json()["message"]
    assert (msg["state"], msg["direction"]) == ("delivered", "out")
    assert msg["external_id"]
    _wait_for(
        lambda: any("[자동응답]" in m["body"] for m in _messages(client, "telegram", "t-1001"))
    )


def test_kakao_send_is_merged_with_echo(client):
    msg = _send(client, "kakao", "k-friend", "곧 도착").json()["message"]
    assert msg["state"] == "sent"
    done = _wait_for(
        lambda: next(
            (
                m
                for m in _messages(client, "kakao", "k-friend")
                if m["id"] == msg["id"] and m["state"] == "delivered"
            ),
            None,
        )
    )
    assert done["external_id"]
    mine = [m for m in _messages(client, "kakao", "k-friend") if m["body"] == "곧 도착"]
    assert len(mine) == 1  # 에코가 새 행을 만들지 않는다


def test_same_client_ref_sends_once(client):
    ref = str(uuid.uuid4())
    first = _send(client, client_ref=ref).json()["message"]
    second = _send(client, client_ref=ref).json()["message"]
    assert first["id"] == second["id"]
    assert sum(m["client_ref"] == ref for m in _messages(client, "telegram", "t-1001")) == 1


def test_failed_send_can_be_retried(client):
    msg = _send(client, body="/fail 테스트").json()["message"]
    assert msg["state"] == "failed"
    again = client.post("/api/chat/retry", json={"message_id": msg["id"]}).json()["message"]
    assert again["state"] == "failed"  # 본문에 /fail이 있어 다시 실패
    packets = client.get("/api/chat/packets").json()["packets"]
    assert any(p["status_code"] == 502 for p in packets)


def test_same_webhook_ten_times_stores_once(client):
    payload = _iris_payload()
    for _ in range(10):
        assert _post_webhook(client, payload).status_code == 200
    matches = [m for m in _messages(client, "kakao", "k-family") if m["external_id"] == "900001"]
    assert len(matches) == 1


def test_forged_host_is_421(client):
    r = client.get("/api/chat/bootstrap", headers={"host": "evil.example:8787"})
    assert r.status_code == 421
    r = client.get("/market/chat", headers={"host": "127.0.0.1:8788"})
    assert r.status_code == 421


def test_unsigned_or_bad_webhook_is_401(client):
    payload = _iris_payload(ext="900002")
    assert _post_webhook(client, payload, sign=False).status_code == 401
    assert _post_webhook(client, payload, secret=b"wrong").status_code == 401
    assert _post_webhook(client, payload, ts=int(time.time()) - 301).status_code == 401
    assert not any(m["external_id"] == "900002" for m in _messages(client, "kakao", "k-family"))


def test_pii_send_is_422_unless_forced(client):
    r = _send(client, body="주민번호 900101-1234567")
    assert r.status_code == 422
    assert r.json() == {"error": "pii_detected", "kinds": ["resident_id"]}
    assert _send(client, body="주민번호 900101-1234567", force=True).status_code == 200


# ── 요청 검증 ────────────────────────────────────────────────


def test_api_requires_session(tmp_path, client):
    client.cookies.clear()
    assert client.get("/api/chat/bootstrap").status_code == 401


def test_post_requires_csrf_and_origin(client):
    headers = dict(client.headers)
    r = client.post(
        "/api/chat/send",
        json={},
        headers={"x-csrf-token": "nope"},
    )
    assert r.status_code == 403
    del client.headers["origin"]
    assert _send(client).status_code == 403
    client.headers.update(headers)
    r = client.post("/api/chat/send", json={}, headers={"origin": "http://evil.example"})
    assert r.status_code == 403


def test_post_requires_json_or_multipart(client):
    r = client.post("/api/chat/send", content=b"body=hi", headers={"content-type": "text/plain"})
    assert r.status_code == 415


def test_oversized_body_rejected_before_parsing(client):
    r = client.post(
        "/api/chat/rooms/kakao/k-family/note",
        content=b"{}",
        headers={"content-type": "application/json", "content-length": str(2 * 1024 * 1024)},
    )
    assert r.status_code == 413


def test_security_headers(client):
    r = client.get("/market/chat")
    assert "script-src 'self'" in r.headers["content-security-policy"]
    assert r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["x-frame-options"] == "DENY"
    cookie = r.headers.get("set-cookie", "")
    assert cookie == "" or ("httponly" in cookie.lower() and "samesite=strict" in cookie.lower())


# ── 첨부 ────────────────────────────────────────────────────


def test_attachments_upload_and_download(client):
    files = [
        ("files", ("사진.png", b"\x89PNG\r\n\x1a\nfake", "image/png")),
        ("files", ("setup.exe", b"MZ fake", "application/x-msdownload")),
    ]
    data = {
        "platform": "telegram",
        "room_id": "t-1002",
        "body": "",
        "client_ref": str(uuid.uuid4()),
    }
    r = client.post("/api/chat/send", data=data, files=files)
    assert r.status_code == 200, r.text
    msg = r.json()["message"]
    names = [a["name"] for a in msg["attachments"]]
    assert names == ["사진.png", "setup.exe.blocked"]

    img = client.get(f"/api/chat/media/{msg['id']}/0")
    assert img.status_code == 200
    assert img.headers["content-type"] == "image/png"
    assert img.headers["content-disposition"].startswith("attachment;")
    assert img.headers["x-content-type-options"] == "nosniff"

    exe = client.get(f"/api/chat/media/{msg['id']}/1")
    assert exe.headers["content-type"] == "application/octet-stream"
    assert 'filename="setup.exe.blocked"' in exe.headers["content-disposition"]
    assert client.get(f"/api/chat/media/{msg['id']}/9").status_code == 404


def test_too_many_files_rejected(client):
    files = [("files", (f"f{i}.txt", b"x", "text/plain")) for i in range(11)]
    data = {"platform": "telegram", "room_id": "t-1002", "client_ref": str(uuid.uuid4())}
    assert client.post("/api/chat/send", data=data, files=files).status_code == 400


def test_room_note_and_favorite(client):
    r = client.post("/api/chat/rooms/kakao/k-team/note", json={"note": "회의 목요일"})
    assert r.json()["room"]["note"] == "회의 목요일"
    r = client.post("/api/chat/rooms/kakao/k-team/favorite", json={"value": True})
    assert r.json()["room"]["is_favorite"] == 1
    rooms = client.get("/api/chat/bootstrap").json()["rooms"]
    assert rooms[0]["room_id"] == "k-team"


def test_healthz(client):
    h = client.get("/healthz").json()
    assert h["ok"] and h["db_writable"]
    assert set(h["connectors"]) == {"kakao", "telegram"}


def test_restart_keeps_data_without_duplicates(tmp_path):
    settings = Settings(
        data_dir=tmp_path,
        iris_secret=SECRET,
        key_protector=StaticProtector(),
        mock_ambient_interval=None,
    )
    for _ in range(2):
        with TestClient(create_app(settings), base_url=BASE) as c:
            unlock(c)
            assert len(c.get("/api/chat/bootstrap").json()["rooms"]) == 5
            assert len(_messages(c, "kakao", "k-family")) == 3
