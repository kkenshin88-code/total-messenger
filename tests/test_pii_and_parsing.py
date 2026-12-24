import json

import pytest

from total_messenger.connectors.kakao_iris import parse_webhook
from total_messenger.logsafe import mask_secrets
from total_messenger.pii import find_pii
from total_messenger.service import mime_for, safe_filename


@pytest.mark.parametrize(
    ("text", "kinds"),
    [
        ("제 주민번호는 900101-1234567 입니다", ["resident_id"]),
        ("9001011234567", ["resident_id"]),
        ("외국인 900101-5234567", ["foreigner_id"]),
        ("카드 4111 1111 1111 1111 로 결제", ["card"]),
        ("카드 4111-1111-1111-1112", []),  # Luhn 실패
        ("전화 010-1234-5678", []),
        ("991399-1234567", []),  # 13월은 날짜가 아니다
        ("주문번호 20261224-0001", []),
        ("", []),
    ],
)
def test_find_pii(text, kinds):
    assert find_pii(text) == kinds


def test_mask_secrets_hides_bot_token():
    token = "123456789:" + "A" * 35
    assert mask_secrets(f"url=/bot{token}/getUpdates") == "url=/bot***/getUpdates"


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("report.pdf", "report.pdf"),
        ("setup.EXE", "setup.EXE.blocked"),
        ("..\\..\\windows\\evil.lnk", "evil.lnk.blocked"),
        ("../../etc/passwd", "passwd"),
        ("a\x00b.txt", "a_b.txt"),
        ("", "file"),
    ],
)
def test_safe_filename(name, expected):
    assert safe_filename(name) == expected


def test_mime_only_for_safe_images():
    assert mime_for("a.png") == "image/png"
    assert mime_for("a.svg") == "application/octet-stream"
    assert mime_for("a.html") == "application/octet-stream"


def test_parse_iris_webhook():
    payload = {
        "msg": "안녕",
        "room": "가족방",
        "sender": "엄마",
        "json": {
            "_id": "3141592653",
            "chat_id": "1800000001",
            "user_id": "42",
            "type": "1",
            "message": "안녕",
            "created_at": "1798000000",
            "v": json.dumps({"isMine": False}),
        },
    }
    msg = parse_webhook(payload)
    assert (msg.platform, msg.room_id, msg.external_id) == ("kakao", "1800000001", "3141592653")
    assert (msg.direction, msg.sender_name, msg.body) == ("in", "엄마", "안녕")
    assert msg.msg_ms == 1798000000_000

    payload["json"]["v"] = json.dumps({"isMine": True})
    assert parse_webhook(payload).direction == "out"


def test_library_url_logs_are_masked_even_at_info(caplog):
    import logging

    from total_messenger.logsafe import protect_library_loggers

    protect_library_loggers()
    lg = logging.getLogger("httpx")
    lg.setLevel(logging.INFO)  # 누가 다시 켜도
    token = "123456789:" + "B" * 35
    with caplog.at_level(logging.INFO, logger="httpx"):
        lg.info("HTTP Request: POST %s", f"https://api.telegram.org/bot{token}/getMe")
    assert token not in caplog.text
    assert "bot***/getMe" in caplog.text
    lg.setLevel(logging.WARNING)
