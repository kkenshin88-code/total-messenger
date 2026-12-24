import pytest

from total_messenger.store import SCHEMA_VERSION, Store, now_ms


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "hub.db")
    s.ensure_connector("kakao", "mock")
    s.ensure_connector("telegram", "mock")
    yield s
    s.close()


def _msg(**kw):
    m = {
        "platform": "kakao",
        "room_id": "r1",
        "room_name": "가족방",
        "external_id": "100",
        "direction": "in",
        "sender_name": "엄마",
        "body": "밥 먹었니",
        "msg_ms": now_ms(),
    }
    m.update(kw)
    return m


def test_schema_version_and_reopen(tmp_path):
    s = Store(tmp_path / "hub.db")
    assert s.schema_version() == SCHEMA_VERSION
    s.close()
    s2 = Store(tmp_path / "hub.db")  # 다시 열어도 마이그레이션이 중복 실행되지 않는다
    assert s2.schema_version() == SCHEMA_VERSION
    s2.close()


def test_same_external_id_is_stored_once(store):
    ids = [store.insert_message(_msg()) for _ in range(10)]
    assert ids[0] is not None
    assert ids[1:] == [None] * 9
    assert store.count_messages() == 1
    assert store.get_room("kakao", "r1")["unread_count"] == 1


def test_room_name_priority(store):
    store.upsert_room("kakao", "r1", "임시", "placeholder")
    store.upsert_room("kakao", "r1", "가족방", "derived")
    store.upsert_room("kakao", "r1", "우리 가족", "user")
    store.upsert_room("kakao", "r1", "가족방(자동)", "derived")
    room = store.get_room("kakao", "r1")
    assert (room["name"], room["name_source"]) == ("우리 가족", "user")


def test_client_ref_is_idempotent(store):
    store.upsert_room("kakao", "r1", "가족방")
    first = store.insert_outbound("kakao", "r1", "ref-1", "안녕", [])
    second = store.insert_outbound("kakao", "r1", "ref-1", "안녕", [])
    assert first[1] is True
    assert second == (first[0], False)
    assert store.count_messages() == 1


def test_echo_matching_fills_external_id(store):
    store.upsert_room("kakao", "r1", "가족방")
    mid, _ = store.insert_outbound("kakao", "r1", "ref-1", "곧 갈게", [])
    store.mark_send_result(mid, ok=True, external_id=None)
    assert store.get_message(mid)["state"] == "sent"

    assert store.match_echo("kakao", "r1", "다른 말", now_ms(), "555") is None
    assert store.match_echo("kakao", "r1", "곧 갈게", now_ms() + 60_000, "555") is None
    assert store.match_echo("kakao", "r1", "곧 갈게", now_ms(), "555") == mid

    msg = store.get_message(mid)
    assert (msg["state"], msg["external_id"]) == ("delivered", "555")
    # 같은 에코가 또 와도 새 행을 만들지 않는다
    assert store.match_echo("kakao", "r1", "곧 갈게", now_ms(), "555") is None
    assert store.insert_message(_msg(external_id="555", direction="out")) is None
    assert store.count_messages() == 1


def test_list_messages_pages_oldest_first(store):
    base = now_ms()
    for i in range(5):
        store.insert_message(_msg(external_id=str(i), body=f"m{i}", msg_ms=base + i))
    page = store.list_messages("kakao", "r1", limit=3)
    assert [m["body"] for m in page] == ["m2", "m3", "m4"]
    older = store.list_messages("kakao", "r1", before_id=page[0]["id"], limit=3)
    assert [m["body"] for m in older] == ["m0", "m1"]
    assert store.get_room("kakao", "r1")["last_seen_ext"] == "4"


def test_delete_rooms_cascades_messages_and_media(store):
    mid = store.insert_message(_msg())
    store.add_media(mid, 0, "ab" * 32, "image/png", 3, "ab/abab")
    store.upsert_room("kakao", "keep", "남길 방")
    assert store.delete_rooms("kakao", ["r1", "missing"]) == ["r1"]
    assert store.get_room("kakao", "r1") is None
    assert store.get_message(mid) is None
    assert store.get_media(mid, 0) is None
    assert store.get_room("kakao", "keep") is not None
    assert store.delete_rooms("kakao", []) == []
