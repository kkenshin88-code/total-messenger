"""Starlette 앱: 라우트, 세션, SSE, 웹훅."""

from __future__ import annotations

import asyncio
import json
import logging
import time
import urllib.parse
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from pydantic import ValidationError
from starlette.applications import Starlette
from starlette.datastructures import UploadFile
from starlette.exceptions import HTTPException
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import (
    FileResponse,
    JSONResponse,
    PlainTextResponse,
    RedirectResponse,
    Response,
    StreamingResponse,
)
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from .auth import PinError, PinManager
from .config import Settings
from .connectors import registry
from .connectors.base import Connector
from .connectors.kakao_iris import parse_webhook as parse_iris_webhook
from .events import EventBus, sse_stream
from .kms import Vault
from .logsafe import mask_secrets
from .security import (
    MAX_FILE_BYTES,
    MAX_FILES,
    SecurityMiddleware,
    SessionManager,
    verify_webhook,
)
from .service import HubService, ServiceError, Upload
from .store import Store, now_ms

log = logging.getLogger(__name__)
WEB_DIR = Path(__file__).parent / "web"

Handler = Callable[[Request], Awaitable[Response]]


IRIS_SECRET_KEY = "iris_webhook_secret"


def mock_options(settings: Settings) -> dict[str, Any]:
    return {
        "reply_delay": settings.mock_reply_delay,
        "echo_delay": settings.mock_echo_delay,
        "ambient_interval": settings.mock_ambient_interval,
    }


def _error(status: int, code: str, **extra: Any) -> JSONResponse:
    return JSONResponse({"error": code, **extra}, status_code=status)


def create_app(
    settings: Settings | None = None, connectors: list[Connector] | None = None
) -> Starlette:
    settings = settings or Settings.from_env()
    sessions = SessionManager(settings.session_ttl_s)
    state: dict[str, Any] = {}

    def svc() -> HubService:
        return state["service"]

    @asynccontextmanager
    async def lifespan(app: Starlette) -> AsyncIterator[None]:
        settings.data_dir.mkdir(parents=True, exist_ok=True)
        vault = Vault(settings.vault_path, settings.key_protector)
        state["vault"] = vault
        state["pin"] = PinManager(vault)
        state["iris_secret"] = settings.iris_secret or vault.get_or_create(IRIS_SECRET_KEY)
        store = Store(settings.db_path)
        service = HubService(
            store,
            connectors
            if connectors is not None
            else registry.build_connectors(
                vault, mock_options(settings), settings.telegram_transport
            ),
            settings.media_dir,
            EventBus(),
        )
        state["service"] = service
        await service.start()
        for conn in list(service.connectors.values()):
            await service.purge_rooms(conn.platform, registry.stale_room_ids(conn))
        try:
            yield
        finally:
            await service.stop()
            store.close()
            vault.close()

    # ── 인증 래퍼 ───────────────────────────────────────────
    def session_required(handler: Handler, authed: bool = True) -> Handler:
        async def wrapped(request: Request) -> Response:
            sid = request.cookies.get(SessionManager.COOKIE)
            if not sessions.is_valid(sid):
                return _error(401, "session_expired")
            if authed and not sessions.is_authed(sid):
                return _error(401, "locked", pin_set=state["pin"].is_set())
            if request.method != "GET" and not sessions.check_csrf(
                sid,  # type: ignore[arg-type]
                request.headers.get("x-csrf-token"),
            ):
                return _error(403, "csrf")
            try:
                return await handler(request)
            except ServiceError as exc:
                return _error(exc.status, exc.code, **exc.extra)

        return wrapped

    async def read_json(request: Request) -> dict[str, Any]:
        try:
            data = await request.json()
        except (ValueError, UnicodeDecodeError):
            raise HTTPException(400, "invalid json") from None
        if not isinstance(data, dict):
            raise HTTPException(400, "json object required")
        return data

    # ── 화면 ────────────────────────────────────────────────
    async def index(request: Request) -> Response:
        return RedirectResponse("/market/chat", status_code=302)

    async def chat_page(request: Request) -> Response:
        resp = FileResponse(WEB_DIR / "chat_hub.html", media_type="text/html; charset=utf-8")
        resp.headers["cache-control"] = "no-store"
        sid = request.cookies.get(SessionManager.COOKIE)
        if not sessions.is_valid(sid):
            resp.set_cookie(
                SessionManager.COOKIE,
                sessions.create(),
                max_age=settings.session_ttl_s,
                httponly=True,
                samesite="strict",
                path="/",
            )
        return resp

    # ── 잠금(PIN) ───────────────────────────────────────────
    async def auth_state(request: Request) -> Response:
        sid = request.cookies[SessionManager.COOKIE]
        return JSONResponse(
            {
                "csrf": sessions.csrf_token(sid),
                "pin_set": state["pin"].is_set(),
                "authed": sessions.is_authed(sid),
            }
        )

    async def auth_setup(request: Request) -> Response:
        data = await read_json(request)
        try:
            state["pin"].setup(data.get("pin", ""))
        except PinError as exc:
            return _error(409 if exc.code == "pin_already_set" else 400, exc.code)
        sessions.authenticate(request.cookies[SessionManager.COOKIE])
        return JSONResponse({"ok": True})

    async def auth_unlock(request: Request) -> Response:
        data = await read_json(request)
        try:
            await asyncio.to_thread(state["pin"].verify, data.get("pin", ""))
        except PinError as exc:
            if exc.code == "locked_out":
                return _error(429, exc.code, retry_after=exc.retry_after)
            return _error(401 if exc.code == "pin_wrong" else 400, exc.code)
        sessions.authenticate(request.cookies[SessionManager.COOKIE])
        return JSONResponse({"ok": True})

    async def auth_lock(request: Request) -> Response:
        sessions.lock(request.cookies[SessionManager.COOKIE])
        return JSONResponse({"ok": True})

    # ── 설정 ────────────────────────────────────────────────
    async def _settings_view() -> dict[str, Any]:
        s = svc()
        conn = s.connectors["telegram"]
        tg_state = await s._db(s.store.get_connector_state, "telegram")
        status = next(
            (
                c["last_status"]
                for c in await s._db(s.store.list_connectors)
                if c["platform"] == "telegram"
            ),
            "",
        )
        bot = getattr(conn, "bot", {}) or {}
        connection = tg_state.get("connection") or {}
        return {
            "telegram": {
                "mode": conn.mode,
                "configured": state["vault"].has(registry.TELEGRAM_TOKEN_KEY),
                "status": status,
                "bot_username": bot.get("username", ""),
                "connection": {
                    "connected": bool(connection.get("id")),
                    "enabled": bool(connection.get("is_enabled")),
                    "can_reply": bool(connection.get("can_reply")),
                    "user_name": connection.get("user_name", ""),
                },
            }
        }

    async def settings_get(request: Request) -> Response:
        return JSONResponse(await _settings_view())

    async def settings_telegram(request: Request) -> Response:
        data = await read_json(request)
        token = data.get("token")
        if not isinstance(token, str):
            return _error(400, "invalid_input")
        try:
            conn, _bot = await registry.configure_telegram(
                state["vault"], token, settings.telegram_transport
            )
        except registry.SetupError as exc:
            return _error(400, exc.code, detail=exc.detail)
        await svc().replace_connector(conn)
        await svc().purge_rooms(conn.platform, registry.stale_room_ids(conn))
        return JSONResponse(await _settings_view())

    async def settings_telegram_clear(request: Request) -> Response:
        conn = registry.clear_telegram(state["vault"], mock_options(settings))
        await svc().replace_connector(conn)
        return JSONResponse(await _settings_view())

    # ── 조회 API ────────────────────────────────────────────
    @session_required
    async def bootstrap(request: Request) -> Response:
        s = svc()
        rooms = await s._db(s.store.list_rooms)
        connectors_ = await s._db(s.store.list_connectors)
        messages: list[dict[str, Any]] = []
        platform, room_id = request.query_params.get("platform"), request.query_params.get("room")
        if platform and room_id:
            messages = await s._db(s.store.list_messages, platform, room_id)
        sid = request.cookies[SessionManager.COOKIE]
        return JSONResponse(
            {
                "csrf": sessions.csrf_token(sid),
                "last_event_id": s.bus.last_id,
                "rooms": rooms,
                "connectors": connectors_,
                "messages": messages,
                "limits": {"max_files": MAX_FILES, "max_file_bytes": MAX_FILE_BYTES},
            }
        )

    @session_required
    async def stream(request: Request) -> Response:
        raw = request.headers.get("last-event-id") or request.query_params.get("last", "")
        bus = svc().bus
        last_id = int(raw) if raw.isdigit() else bus.last_id
        return StreamingResponse(
            sse_stream(bus, last_id, request.is_disconnected),
            media_type="text/event-stream",
            headers={"cache-control": "no-store", "x-accel-buffering": "no"},
        )

    @session_required
    async def room_messages(request: Request) -> Response:
        s = svc()
        p = request.path_params
        before = request.query_params.get("before_id", "")
        limit = request.query_params.get("limit", "50")
        msgs = await s._db(
            s.store.list_messages,
            p["platform"],
            p["room_id"],
            int(before) if before.isdigit() else None,
            min(int(limit), 200) if limit.isdigit() else 50,
        )
        return JSONResponse({"messages": msgs})

    @session_required
    async def room_action(request: Request) -> Response:
        s = svc()
        p = request.path_params
        platform, room_id, action = p["platform"], p["room_id"], p["action"]
        if await s._db(s.store.get_room, platform, room_id) is None:
            return _error(404, "not_found")
        data = await read_json(request)
        if action == "read":
            await s._db(s.store.mark_read, platform, room_id)
        elif action == "note":
            note = data.get("note", "")
            if not isinstance(note, str) or len(note) > 10_000:
                return _error(400, "invalid_input")
            await s._db(s.store.set_room_note, platform, room_id, note)
        elif action == "favorite":
            await s._db(s.store.set_room_favorite, platform, room_id, bool(data.get("value")))
        else:
            return _error(404, "not_found")
        return JSONResponse({"room": await s.publish_room(platform, room_id)})

    @session_required
    async def packets(request: Request) -> Response:
        s = svc()
        return JSONResponse({"packets": await s._db(s.store.list_packet_logs, 100)})

    @session_required
    async def media(request: Request) -> Response:
        s = svc()
        mid, idx = request.path_params["message_id"], request.path_params["idx"]
        row = await s._db(s.store.get_media, mid, idx)
        msg = await s._db(s.store.get_message, mid)
        path = s.media_path(row["path"]) if row else None
        if row is None or msg is None or path is None:
            return _error(404, "not_found")
        att = next((a for a in msg["attachments"] if a["idx"] == idx), None)
        name = att["name"] if att else f"file-{idx}"
        ascii_name = name.encode("ascii", "replace").decode().replace("?", "_").replace('"', "_")
        return FileResponse(
            path,
            media_type=row["mime"],
            headers={
                # 첨부는 항상 내려받기로만 준다(자동 실행·인라인 해석 방지).
                "content-disposition": f'attachment; filename="{ascii_name}"; '
                f"filename*=UTF-8''{urllib.parse.quote(name)}",
                "x-content-type-options": "nosniff",
                "cache-control": "private, max-age=3600",
            },
        )

    # ── 발신 API ────────────────────────────────────────────
    @session_required
    async def send(request: Request) -> Response:
        ctype = request.headers.get("content-type", "")
        uploads: list[Upload] = []
        if ctype.startswith("multipart/form-data"):
            async with request.form(max_files=MAX_FILES, max_fields=20) as form:
                fields = {k: v for k, v in form.multi_items() if isinstance(v, str)}
                for f in form.getlist("files"):
                    if not isinstance(f, UploadFile):
                        continue
                    data = await f.read(MAX_FILE_BYTES + 1)
                    if len(data) > MAX_FILE_BYTES:
                        return _error(413, "file_too_large", limit=MAX_FILE_BYTES)
                    uploads.append(Upload(f.filename or "file", data))
            data: dict[str, Any] = fields
            data["force"] = fields.get("force") in ("1", "true")
        else:
            data = await read_json(request)
        for key in ("platform", "room_id", "client_ref"):
            if not isinstance(data.get(key), str):
                return _error(400, "invalid_input", field=key)
        body = data.get("body", "")
        if not isinstance(body, str):
            return _error(400, "invalid_input", field="body")
        msg = await svc().send(
            data["platform"],
            data["room_id"],
            body,
            data["client_ref"],
            uploads,
            force=bool(data.get("force")),
        )
        return JSONResponse({"message": msg})

    @session_required
    async def retry(request: Request) -> Response:
        data = await read_json(request)
        mid = data.get("message_id")
        if not isinstance(mid, int):
            return _error(400, "invalid_input")
        return JSONResponse({"message": await svc().retry(mid)})

    # ── 웹훅 ────────────────────────────────────────────────
    async def iris_webhook(request: Request) -> Response:
        started = time.monotonic()
        body = await request.body()
        s = svc()
        ok = verify_webhook(
            state["iris_secret"],
            request.headers.get("x-iris-timestamp"),
            request.headers.get("x-iris-signature"),
            body,
        )
        status, summary = 200, ""
        if not ok:
            status, summary = 401, "bad signature"
        else:
            try:
                msg = parse_iris_webhook(json.loads(body))
                stored = await s.ingest(msg)
                summary = f"room={msg.room_id} ext={msg.external_id} new={stored}"
            except (ValueError, ValidationError) as exc:
                status, summary = 400, f"invalid payload: {type(exc).__name__}"
        await s._db(
            s.store.add_packet_log,
            "in_webhook",
            "POST",
            "/api/webhooks/iris",
            status,
            int((time.monotonic() - started) * 1000),
            mask_secrets(summary),
        )
        if status != 200:
            return _error(status, "unauthorized" if status == 401 else "invalid_payload")
        return JSONResponse({"ok": True})

    async def healthz(request: Request) -> Response:
        h = await svc().health()
        h["time_ms"] = now_ms()
        return JSONResponse(h, status_code=200 if h["ok"] else 503)

    async def http_error(request: Request, exc: Exception) -> Response:
        assert isinstance(exc, HTTPException)
        return PlainTextResponse(exc.detail, status_code=exc.status_code)

    routes = [
        Route("/", index),
        Route("/market/chat", chat_page),
        Mount("/static", StaticFiles(directory=WEB_DIR), name="static"),
        Route("/api/auth/state", session_required(auth_state, authed=False)),
        Route("/api/auth/setup", session_required(auth_setup, authed=False), methods=["POST"]),
        Route("/api/auth/unlock", session_required(auth_unlock, authed=False), methods=["POST"]),
        Route("/api/auth/lock", session_required(auth_lock, authed=False), methods=["POST"]),
        Route("/api/settings", session_required(settings_get)),
        Route("/api/settings/telegram", session_required(settings_telegram), methods=["POST"]),
        Route(
            "/api/settings/telegram/clear",
            session_required(settings_telegram_clear),
            methods=["POST"],
        ),
        Route("/api/chat/bootstrap", bootstrap),
        Route("/api/chat/stream", stream),
        Route("/api/chat/rooms/{platform}/{room_id}/messages", room_messages),
        Route("/api/chat/rooms/{platform}/{room_id}/{action}", room_action, methods=["POST"]),
        Route("/api/chat/packets", packets),
        Route("/api/chat/media/{message_id:int}/{idx:int}", media),
        Route("/api/chat/send", send, methods=["POST"]),
        Route("/api/chat/retry", retry, methods=["POST"]),
        Route("/api/webhooks/iris", iris_webhook, methods=["POST"]),
        Route("/healthz", healthz),
    ]
    return Starlette(
        routes=routes,
        lifespan=lifespan,
        middleware=[
            Middleware(
                SecurityMiddleware,
                allowed_hosts=settings.allowed_hosts,
                allowed_origins=settings.allowed_origins,
            )
        ],
        exception_handlers={HTTPException: http_error},
    )
