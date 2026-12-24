"""요청 검증: Host·Origin·Content-Type·본문 크기(ASGI 미들웨어), 세션·CSRF, 웹훅 HMAC."""

from __future__ import annotations

import hashlib
import hmac
import secrets
import time
from collections.abc import Iterable

from starlette.types import ASGIApp, Message, Receive, Scope, Send

UNSAFE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}
ALLOWED_CONTENT_TYPES = {"application/json", "multipart/form-data"}
MB = 1024 * 1024
MAX_SEND_BYTES = 210 * MB  # 첨부 10개 × 20MB + 여유
MAX_FILE_BYTES = 20 * MB
MAX_FILES = 10
MAX_OTHER_BYTES = 1 * MB
WEBHOOK_PREFIX = "/api/webhooks/"
SIGNATURE_WINDOW_S = 300

CSP = (
    "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self'; "
    "connect-src 'self'; font-src 'self'; base-uri 'none'; form-action 'self'; "
    "frame-ancestors 'none'"
)
SECURITY_HEADERS = [
    (b"content-security-policy", CSP.encode()),
    (b"x-content-type-options", b"nosniff"),
    (b"referrer-policy", b"no-referrer"),
    (b"x-frame-options", b"DENY"),
    (b"cross-origin-opener-policy", b"same-origin"),
    (b"cross-origin-resource-policy", b"same-origin"),
]


def body_limit(path: str) -> int:
    return MAX_SEND_BYTES if path == "/api/chat/send" else MAX_OTHER_BYTES


class SecurityMiddleware:
    """본문을 읽기 전에 요청을 거른다. 모든 응답에 보안 헤더를 붙인다."""

    def __init__(
        self, app: ASGIApp, allowed_hosts: Iterable[str], allowed_origins: Iterable[str]
    ) -> None:
        self.app = app
        self.allowed_hosts = frozenset(allowed_hosts)
        self.allowed_origins = frozenset(allowed_origins)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope["headers"]}
        path: str = scope["path"]

        # DNS 리바인딩 방어
        if headers.get("host", "") not in self.allowed_hosts:
            await _reject(send, 421, "misdirected request")
            return
        if scope["type"] == "websocket":
            await _reject(send, 403, "websocket not supported")
            return

        method = scope["method"]
        origin = headers.get("origin")
        if method in UNSAFE_METHODS:
            is_webhook = path.startswith(WEBHOOK_PREFIX)
            if origin is not None and origin not in self.allowed_origins:
                await _reject(send, 403, "bad origin")
                return
            if origin is None and not is_webhook:
                await _reject(send, 403, "origin required")
                return
            ctype = headers.get("content-type", "").split(";", 1)[0].strip().lower()
            if ctype not in ALLOWED_CONTENT_TYPES:
                await _reject(send, 415, "unsupported content type")
                return
            raw_len = headers.get("content-length")
            if raw_len is None:
                await _reject(send, 411, "content-length required")
                return
            if not raw_len.isdigit():
                await _reject(send, 400, "bad content-length")
                return
            limit = body_limit(path)
            if int(raw_len) > limit:
                await _reject(send, 413, "payload too large")
                return
            receive = _limited_receive(receive, limit)

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                hdrs = list(message.get("headers", []))
                present = {k.lower() for k, _ in hdrs}
                hdrs += [(k, v) for k, v in SECURITY_HEADERS if k not in present]
                if path.startswith("/api/") and b"cache-control" not in present:
                    hdrs.append((b"cache-control", b"no-store"))
                message["headers"] = hdrs
            await send(message)

        await self.app(scope, receive, send_with_headers)


def _limited_receive(receive: Receive, limit: int) -> Receive:
    seen = 0

    async def wrapped() -> Message:
        nonlocal seen
        message = await receive()
        if message["type"] == "http.request":
            seen += len(message.get("body", b""))
            if seen > limit:  # Content-Length를 속인 경우: 연결이 끊긴 것으로 처리
                return {"type": "http.disconnect"}
        return message

    return wrapped


async def _reject(send: Send, status: int, text: str) -> None:
    body = text.encode()
    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": [
                (b"content-type", b"text/plain; charset=utf-8"),
                (b"content-length", str(len(body)).encode()),
                *SECURITY_HEADERS,
            ],
        }
    )
    await send({"type": "http.response.body", "body": body})


class SessionManager:
    """메모리 세션. 서버를 다시 시작하면 모두 만료된다.

    세션은 페이지를 열 때 익명으로 만들어지고, PIN으로 잠금을 풀면 12시간 동안 인증 상태가 된다.
    """

    COOKIE = "tm_session"
    MAX_SESSIONS = 200

    def __init__(self, ttl_s: int, clock=time.monotonic) -> None:
        self.ttl_s = ttl_s
        self._clock = clock
        self._key = secrets.token_bytes(32)
        # sid -> (세션 만료 시각, 인증 만료 시각 또는 0)
        self._sessions: dict[str, tuple[float, float]] = {}

    def create(self) -> str:
        self._purge()
        if len(self._sessions) >= self.MAX_SESSIONS:
            oldest = min(self._sessions, key=lambda s: self._sessions[s][0])
            del self._sessions[oldest]
        sid = secrets.token_urlsafe(32)
        self._sessions[sid] = (self._clock() + self.ttl_s, 0.0)
        return sid

    def is_valid(self, sid: str | None) -> bool:
        if not sid or sid not in self._sessions:
            return False
        expiry, _ = self._sessions[sid]
        if expiry < self._clock():
            del self._sessions[sid]
            return False
        return True

    def is_authed(self, sid: str | None) -> bool:
        return self.is_valid(sid) and self._sessions[sid][1] > self._clock()  # type: ignore[index]

    def authenticate(self, sid: str) -> None:
        until = self._clock() + self.ttl_s
        self._sessions[sid] = (until, until)

    def lock(self, sid: str) -> None:
        if sid in self._sessions:
            self._sessions[sid] = (self._sessions[sid][0], 0.0)

    def lock_all(self) -> None:
        for sid in list(self._sessions):
            self.lock(sid)

    def csrf_token(self, sid: str) -> str:
        return hmac.new(self._key, sid.encode(), hashlib.sha256).hexdigest()

    def check_csrf(self, sid: str, token: str | None) -> bool:
        return bool(token) and hmac.compare_digest(self.csrf_token(sid), token or "")

    def _purge(self) -> None:
        now = self._clock()
        for sid in [s for s, (exp, _) in self._sessions.items() if exp < now]:
            del self._sessions[sid]


def sign_webhook(secret: bytes, timestamp: str, body: bytes) -> str:
    mac = hmac.new(secret, timestamp.encode() + body, hashlib.sha256).hexdigest()
    return f"sha256={mac}"


def verify_webhook(
    secret: bytes,
    timestamp: str | None,
    signature: str | None,
    body: bytes,
    now_s: float | None = None,
) -> bool:
    if not timestamp or not signature or not timestamp.isdigit():
        return False
    now_s = time.time() if now_s is None else now_s
    if abs(now_s - int(timestamp)) > SIGNATURE_WINDOW_S:
        return False
    return hmac.compare_digest(sign_webhook(secret, timestamp, body), signature)
