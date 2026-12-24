import pytest
from starlette.testclient import TestClient

from total_messenger.app import create_app
from total_messenger.auth import MAX_FAILURES, PinError, PinManager
from total_messenger.config import Settings
from total_messenger.kms import StaticProtector, Vault
from total_messenger.security import SessionManager

BASE = "http://127.0.0.1:8787"


@pytest.fixture
def anon(tmp_path):
    settings = Settings(
        data_dir=tmp_path, key_protector=StaticProtector(), mock_ambient_interval=None
    )
    with TestClient(create_app(settings), base_url=BASE) as c:
        c.get("/market/chat")
        csrf = c.get("/api/auth/state").json()["csrf"]
        c.headers.update({"origin": BASE, "x-csrf-token": csrf})
        yield c


def test_locked_until_pin_setup(anon):
    r = anon.get("/api/chat/bootstrap")
    assert r.status_code == 401
    assert r.json() == {"error": "locked", "pin_set": False}
    assert anon.post("/api/auth/setup", json={"pin": "12"}).json()["error"] == "pin_format"
    assert anon.post("/api/auth/setup", json={"pin": "123456"}).status_code == 200
    assert anon.get("/api/chat/bootstrap").status_code == 200
    # 두 번째 설정은 거부(기존 PIN을 덮어쓰지 못하게)
    assert anon.post("/api/auth/setup", json={"pin": "999999"}).status_code == 409


def test_lock_and_unlock(anon):
    anon.post("/api/auth/setup", json={"pin": "123456"})
    assert anon.post("/api/auth/lock", json={}).status_code == 200
    assert anon.get("/api/chat/bootstrap").json()["error"] == "locked"
    assert anon.post("/api/auth/unlock", json={"pin": "000000"}).status_code == 401
    assert anon.post("/api/auth/unlock", json={"pin": "123456"}).status_code == 200
    assert anon.get("/api/chat/bootstrap").status_code == 200


def test_unlock_needs_csrf(anon):
    anon.post("/api/auth/setup", json={"pin": "123456"})
    anon.post("/api/auth/lock", json={})
    r = anon.post("/api/auth/unlock", json={"pin": "123456"}, headers={"x-csrf-token": "x"})
    assert r.status_code == 403


def test_repeated_failures_lock_out(anon):
    anon.post("/api/auth/setup", json={"pin": "123456"})
    anon.post("/api/auth/lock", json={})
    codes = [
        anon.post("/api/auth/unlock", json={"pin": "000000"}).status_code
        for _ in range(MAX_FAILURES)
    ]
    assert codes[-1] == 429
    r = anon.post("/api/auth/unlock", json={"pin": "123456"})  # 맞는 PIN도 잠금 중엔 거부
    assert r.status_code == 429
    assert r.json()["retry_after"] > 0


def test_pin_hash_not_stored_in_plaintext(tmp_path):
    path = tmp_path / "kms_vault.db"
    v = Vault(path, StaticProtector())
    PinManager(v).setup("135791")
    v.close()
    assert b"135791" not in path.read_bytes()


def test_lockout_expires():
    now = [1000.0]
    v_path = None  # noqa: F841
    import tempfile
    from pathlib import Path

    with tempfile.TemporaryDirectory() as d:
        v = Vault(Path(d) / "v.db", StaticProtector())
        pm = PinManager(v, clock=lambda: now[0])
        pm.setup("1234")
        for _ in range(MAX_FAILURES):
            with pytest.raises(PinError):
                pm.verify("0000")
        with pytest.raises(PinError) as exc:
            pm.verify("1234")
        assert exc.value.code == "locked_out"
        now[0] += 61
        pm.verify("1234")
        v.close()


def test_session_auth_expires():
    now = [0.0]
    sm = SessionManager(ttl_s=100, clock=lambda: now[0])
    sid = sm.create()
    assert sm.is_valid(sid) and not sm.is_authed(sid)
    sm.authenticate(sid)
    assert sm.is_authed(sid)
    now[0] = 101
    assert not sm.is_authed(sid)
    assert not sm.is_valid(sid)
