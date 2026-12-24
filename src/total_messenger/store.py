"""SQLite 저장소: 스키마·마이그레이션·단일 writer.

- 모든 시간은 UTC epoch 밀리초 INTEGER.
- 모든 쓰기는 INSERT ... ON CONFLICT로 멱등하게 처리하고, 중복 방지는 UNIQUE 제약이 맡는다.
- 쓰기는 연결 하나와 잠금 하나로 직렬화하고, 읽기는 스레드마다 연결을 따로 연다.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, TypeVar

T = TypeVar("T")

PLATFORMS = ("kakao", "telegram")
NAME_PRIORITY = {"placeholder": 0, "derived": 1, "user": 2}
ECHO_WINDOW_MS = 30_000

# 인덱스 i의 SQL을 실행하면 user_version이 i+1이 된다. 기존 항목은 고치지 말고 뒤에 추가한다.
MIGRATIONS: list[str] = [
    """
    CREATE TABLE connectors (
      platform      TEXT PRIMARY KEY CHECK (platform IN ('kakao','telegram')),
      enabled       INTEGER NOT NULL DEFAULT 1,
      mode          TEXT NOT NULL DEFAULT 'mock' CHECK (mode IN ('mock','live')),
      endpoint_url  TEXT NOT NULL DEFAULT '',
      secret_ref    TEXT NOT NULL DEFAULT '',
      cursor        TEXT NOT NULL DEFAULT '',
      last_status   TEXT NOT NULL DEFAULT '',
      updated_ms    INTEGER NOT NULL
    );

    CREATE TABLE rooms (
      platform      TEXT NOT NULL REFERENCES connectors(platform),
      room_id       TEXT NOT NULL,
      name          TEXT NOT NULL,
      name_source   TEXT NOT NULL DEFAULT 'placeholder'
                    CHECK (name_source IN ('placeholder','derived','user')),
      kind          TEXT NOT NULL DEFAULT 'group',
      member_count  INTEGER NOT NULL DEFAULT 0,
      last_msg_ms   INTEGER NOT NULL DEFAULT 0,
      last_preview  TEXT NOT NULL DEFAULT '',
      last_seen_ext TEXT NOT NULL DEFAULT '',
      unread_count  INTEGER NOT NULL DEFAULT 0,
      is_favorite   INTEGER NOT NULL DEFAULT 0,
      note          TEXT NOT NULL DEFAULT '',
      PRIMARY KEY (platform, room_id)
    );
    CREATE INDEX rooms_order ON rooms (is_favorite DESC, last_msg_ms DESC);

    CREATE TABLE messages (
      id            INTEGER PRIMARY KEY,
      platform      TEXT NOT NULL,
      room_id       TEXT NOT NULL,
      external_id   TEXT,
      direction     TEXT NOT NULL CHECK (direction IN ('in','out')),
      state         TEXT NOT NULL DEFAULT 'delivered'
                    CHECK (state IN ('pending','sent','delivered','failed')),
      client_ref    TEXT,
      sender_id     TEXT NOT NULL DEFAULT '',
      sender_name   TEXT NOT NULL DEFAULT '',
      msg_type      TEXT NOT NULL DEFAULT 'text',
      body          TEXT NOT NULL DEFAULT '',
      attachments   TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(attachments)),
      msg_ms        INTEGER NOT NULL,
      is_pinned     INTEGER NOT NULL DEFAULT 0,
      FOREIGN KEY (platform, room_id) REFERENCES rooms(platform, room_id) ON DELETE CASCADE
    );
    CREATE UNIQUE INDEX messages_ext ON messages (platform, room_id, external_id)
      WHERE external_id IS NOT NULL;
    CREATE UNIQUE INDEX messages_client_ref ON messages (client_ref)
      WHERE client_ref IS NOT NULL;
    CREATE INDEX messages_poll ON messages (platform, room_id, id);

    CREATE TABLE packet_logs (
      id            INTEGER PRIMARY KEY,
      direction     TEXT NOT NULL,
      method        TEXT NOT NULL,
      endpoint      TEXT NOT NULL,
      status_code   INTEGER NOT NULL,
      latency_ms    INTEGER NOT NULL DEFAULT 0,
      summary       TEXT NOT NULL DEFAULT '',
      created_ms    INTEGER NOT NULL
    );
    CREATE INDEX packet_logs_time ON packet_logs (created_ms);

    CREATE TABLE media_cache (
      message_id    INTEGER NOT NULL REFERENCES messages(id) ON DELETE CASCADE,
      idx           INTEGER NOT NULL,
      sha256        TEXT NOT NULL,
      mime          TEXT NOT NULL,
      bytes         INTEGER NOT NULL,
      path          TEXT NOT NULL,
      PRIMARY KEY (message_id, idx)
    );
    """,
    # v2: 커넥터별 상태(JSON). 예: 텔레그램 business_connection.
    """
    ALTER TABLE connectors ADD COLUMN state TEXT NOT NULL DEFAULT '{}'
      CHECK (json_valid(state));
    """,
]

SCHEMA_VERSION = len(MIGRATIONS)


def now_ms() -> int:
    return time.time_ns() // 1_000_000


def _message_row(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    d = dict(row)
    d["attachments"] = json.loads(d["attachments"])
    return d


class Store:
    def __init__(self, path: Path | str) -> None:
        self.path = str(path)
        self._write_lock = threading.Lock()
        self._local = threading.local()
        self._all_conns: list[sqlite3.Connection] = []
        self._conns_lock = threading.Lock()
        self._writer = self._connect()
        self._migrate()

    # ── 연결 ────────────────────────────────────────────────
    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA busy_timeout = 5000")
        with self._conns_lock:
            self._all_conns.append(conn)
        return conn

    def _reader(self) -> sqlite3.Connection:
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = self._connect()
            self._local.conn = conn
        return conn

    def close(self) -> None:
        with self._conns_lock:
            for conn in self._all_conns:
                conn.close()
            self._all_conns.clear()

    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        with self._write_lock:
            self._writer.execute("BEGIN IMMEDIATE")
            try:
                yield self._writer
            except BaseException:
                self._writer.execute("ROLLBACK")
                raise
            else:
                self._writer.execute("COMMIT")

    def write(self, fn: Callable[[sqlite3.Connection], T]) -> T:
        with self._tx() as conn:
            return fn(conn)

    def _migrate(self) -> None:
        with self._write_lock:
            version = self._writer.execute("PRAGMA user_version").fetchone()[0]
            if version > SCHEMA_VERSION:
                raise RuntimeError(f"DB 스키마 v{version}가 코드(v{SCHEMA_VERSION})보다 새롭습니다")
            for target in range(version + 1, SCHEMA_VERSION + 1):
                # executescript는 자체적으로 COMMIT하므로 스크립트 안에서 트랜잭션을 연다.
                self._writer.executescript(
                    f"BEGIN;\n{MIGRATIONS[target - 1]}\nPRAGMA user_version = {target};\nCOMMIT;"
                )

    def schema_version(self) -> int:
        return self._reader().execute("PRAGMA user_version").fetchone()[0]

    def is_writable(self) -> bool:
        try:
            with self._tx() as conn:
                conn.execute("CREATE TEMP TABLE IF NOT EXISTS _probe (x)")
            return True
        except sqlite3.Error:
            return False

    # ── 커넥터 ──────────────────────────────────────────────
    def ensure_connector(self, platform: str, mode: str) -> None:
        self.write(
            lambda c: c.execute(
                "INSERT INTO connectors (platform, mode, updated_ms) VALUES (?, ?, ?)"
                " ON CONFLICT (platform) DO UPDATE SET mode = excluded.mode,"
                # 모드가 바뀌면 이전 모드의 cursor·state를 이어 쓰지 않는다.
                " cursor = CASE WHEN connectors.mode = excluded.mode"
                " THEN connectors.cursor ELSE '' END,"
                " state = CASE WHEN connectors.mode = excluded.mode"
                " THEN connectors.state ELSE '{}' END,"
                " updated_ms = excluded.updated_ms",
                (platform, mode, now_ms()),
            )
        )

    def set_connector_status(self, platform: str, status: str) -> None:
        self.write(
            lambda c: c.execute(
                "UPDATE connectors SET last_status = ?, updated_ms = ? WHERE platform = ?",
                (status, now_ms(), platform),
            )
        )

    def get_cursor(self, platform: str) -> str:
        row = (
            self._reader()
            .execute("SELECT cursor FROM connectors WHERE platform = ?", (platform,))
            .fetchone()
        )
        return row[0] if row else ""

    def set_cursor(self, platform: str, cursor: str) -> None:
        self.write(
            lambda c: c.execute(
                "UPDATE connectors SET cursor = ?, updated_ms = ? WHERE platform = ?",
                (cursor, now_ms(), platform),
            )
        )

    def get_connector_state(self, platform: str) -> dict[str, Any]:
        row = (
            self._reader()
            .execute("SELECT state FROM connectors WHERE platform = ?", (platform,))
            .fetchone()
        )
        return json.loads(row[0]) if row else {}

    def set_connector_state(self, platform: str, state: dict[str, Any]) -> None:
        self.write(
            lambda c: c.execute(
                "UPDATE connectors SET state = ?, updated_ms = ? WHERE platform = ?",
                (json.dumps(state, ensure_ascii=False), now_ms(), platform),
            )
        )

    def reset_connector(self, platform: str, mode: str) -> None:
        """모드 전환 시 cursor·state를 비운다(다른 봇의 offset을 이어 쓰지 않도록)."""
        self.write(
            lambda c: c.execute(
                "UPDATE connectors SET mode = ?, cursor = '', state = '{}', last_status = '',"
                " updated_ms = ? WHERE platform = ?",
                (mode, now_ms(), platform),
            )
        )

    def list_connectors(self) -> list[dict[str, Any]]:
        rows = self._reader().execute(
            "SELECT platform, enabled, mode, last_status, updated_ms FROM connectors"
            " ORDER BY platform"
        )
        return [dict(r) for r in rows]

    # ── 방 ──────────────────────────────────────────────────
    @staticmethod
    def _upsert_room(
        c: sqlite3.Connection,
        platform: str,
        room_id: str,
        name: str,
        name_source: str,
        kind: str,
        member_count: int,
    ) -> None:
        if not name:
            name, name_source = room_id, "placeholder"
        c.execute(
            """
            INSERT INTO rooms (platform, room_id, name, name_source, kind, member_count)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT (platform, room_id) DO UPDATE SET
              name = CASE WHEN ? >= (CASE rooms.name_source WHEN 'user' THEN 2
                                     WHEN 'derived' THEN 1 ELSE 0 END)
                          THEN excluded.name ELSE rooms.name END,
              name_source = CASE WHEN ? >= (CASE rooms.name_source WHEN 'user' THEN 2
                                            WHEN 'derived' THEN 1 ELSE 0 END)
                                 THEN excluded.name_source ELSE rooms.name_source END,
              kind = excluded.kind,
              member_count = MAX(rooms.member_count, excluded.member_count)
            """,
            (
                platform,
                room_id,
                name,
                name_source,
                kind,
                member_count,
                NAME_PRIORITY[name_source],
                NAME_PRIORITY[name_source],
            ),
        )

    def upsert_room(
        self,
        platform: str,
        room_id: str,
        name: str,
        name_source: str = "derived",
        kind: str = "group",
        member_count: int = 0,
    ) -> None:
        self.write(
            lambda c: self._upsert_room(c, platform, room_id, name, name_source, kind, member_count)
        )

    def get_room(self, platform: str, room_id: str) -> dict[str, Any] | None:
        row = (
            self._reader()
            .execute("SELECT * FROM rooms WHERE platform = ? AND room_id = ?", (platform, room_id))
            .fetchone()
        )
        return dict(row) if row else None

    def list_rooms(self) -> list[dict[str, Any]]:
        rows = self._reader().execute(
            "SELECT * FROM rooms ORDER BY is_favorite DESC, last_msg_ms DESC, name"
        )
        return [dict(r) for r in rows]

    def delete_rooms(self, platform: str, room_ids: list[str]) -> list[str]:
        """방과 그 메시지(미디어 행 포함, CASCADE)를 지운다. 실제로 지운 room_id 목록."""
        if not room_ids:
            return []

        def fn(c: sqlite3.Connection) -> list[str]:
            marks = ",".join("?" * len(room_ids))
            rows = c.execute(
                f"DELETE FROM rooms WHERE platform = ? AND room_id IN ({marks}) RETURNING room_id",
                [platform, *room_ids],
            ).fetchall()
            return [r[0] for r in rows]

        return self.write(fn)

    def mark_read(self, platform: str, room_id: str) -> None:
        self.write(
            lambda c: c.execute(
                "UPDATE rooms SET unread_count = 0 WHERE platform = ? AND room_id = ?",
                (platform, room_id),
            )
        )

    def set_room_note(self, platform: str, room_id: str, note: str) -> None:
        self.write(
            lambda c: c.execute(
                "UPDATE rooms SET note = ? WHERE platform = ? AND room_id = ?",
                (note, platform, room_id),
            )
        )

    def set_room_favorite(self, platform: str, room_id: str, value: bool) -> None:
        self.write(
            lambda c: c.execute(
                "UPDATE rooms SET is_favorite = ? WHERE platform = ? AND room_id = ?",
                (1 if value else 0, platform, room_id),
            )
        )

    # ── 메시지 ──────────────────────────────────────────────
    @staticmethod
    def _touch_room(c: sqlite3.Connection, m: dict[str, Any]) -> None:
        preview = m["body"][:80] if m["body"] else f"[{m['msg_type']}]"
        c.execute(
            """
            UPDATE rooms SET
              last_msg_ms  = MAX(last_msg_ms, :msg_ms),
              last_preview = CASE WHEN :msg_ms >= last_msg_ms THEN :preview ELSE last_preview END,
              last_seen_ext = CASE WHEN :ext IS NOT NULL AND :msg_ms >= last_msg_ms
                                   THEN :ext ELSE last_seen_ext END,
              unread_count = unread_count + (CASE WHEN :direction = 'in' THEN 1 ELSE 0 END)
            WHERE platform = :platform AND room_id = :room_id
            """,
            {
                "msg_ms": m["msg_ms"],
                "preview": preview,
                "ext": m.get("external_id"),
                "direction": m["direction"],
                "platform": m["platform"],
                "room_id": m["room_id"],
            },
        )

    def insert_message(self, m: dict[str, Any]) -> int | None:
        """외부에서 받은 메시지를 저장한다. 이미 있으면 None (멱등)."""

        def fn(c: sqlite3.Connection) -> int | None:
            self._upsert_room(
                c,
                m["platform"],
                m["room_id"],
                m.get("room_name", ""),
                "derived" if m.get("room_name") else "placeholder",
                m.get("room_kind", "group"),
                0,
            )
            row = c.execute(
                """
                INSERT INTO messages (platform, room_id, external_id, direction, state,
                  sender_id, sender_name, msg_type, body, attachments, msg_ms)
                VALUES (?, ?, ?, ?, 'delivered', ?, ?, ?, ?, ?, ?)
                ON CONFLICT DO NOTHING
                RETURNING id
                """,
                (
                    m["platform"],
                    m["room_id"],
                    m["external_id"],
                    m["direction"],
                    m.get("sender_id", ""),
                    m.get("sender_name", ""),
                    m.get("msg_type", "text"),
                    m.get("body", ""),
                    json.dumps(m.get("attachments", []), ensure_ascii=False),
                    m["msg_ms"],
                ),
            ).fetchone()
            if row is None:
                return None
            self._touch_room(c, m)
            return row[0]

        return self.write(fn)

    def insert_outbound(
        self,
        platform: str,
        room_id: str,
        client_ref: str,
        body: str,
        attachments: list[dict[str, Any]],
        msg_type: str = "text",
    ) -> tuple[int, bool]:
        """발신 대기 행을 만든다. 같은 client_ref가 이미 있으면 (기존 id, False)."""

        def fn(c: sqlite3.Connection) -> tuple[int, bool]:
            m = {
                "platform": platform,
                "room_id": room_id,
                "direction": "out",
                "body": body,
                "msg_type": msg_type,
                "msg_ms": now_ms(),
                "external_id": None,
            }
            row = c.execute(
                """
                INSERT INTO messages (platform, room_id, direction, state, client_ref,
                  sender_name, msg_type, body, attachments, msg_ms)
                VALUES (?, ?, 'out', 'pending', ?, '나', ?, ?, ?, ?)
                ON CONFLICT DO NOTHING
                RETURNING id
                """,
                (
                    platform,
                    room_id,
                    client_ref,
                    msg_type,
                    body,
                    json.dumps(attachments, ensure_ascii=False),
                    m["msg_ms"],
                ),
            ).fetchone()
            if row is None:
                existing = c.execute(
                    "SELECT id FROM messages WHERE client_ref = ?", (client_ref,)
                ).fetchone()
                return existing[0], False
            self._touch_room(c, m)
            return row[0], True

        return self.write(fn)

    def set_attachments(self, message_id: int, attachments: list[dict[str, Any]]) -> None:
        self.write(
            lambda c: c.execute(
                "UPDATE messages SET attachments = ? WHERE id = ?",
                (json.dumps(attachments, ensure_ascii=False), message_id),
            )
        )

    def mark_send_result(self, message_id: int, ok: bool, external_id: str | None) -> None:
        """발신 결과 반영. external_id가 있으면 delivered, 없으면 sent(에코 대기)."""
        if not ok:
            state = "failed"
        elif external_id:
            state = "delivered"
        else:
            state = "sent"

        def fn(c: sqlite3.Connection) -> None:
            try:
                c.execute(
                    "UPDATE messages SET state = ?, external_id = COALESCE(?, external_id)"
                    " WHERE id = ?",
                    (state, external_id, message_id),
                )
            except sqlite3.IntegrityError:
                # 에코가 먼저 도착해 같은 external_id 행이 이미 생겼다면 상태만 맞춘다.
                c.execute("UPDATE messages SET state = ? WHERE id = ?", (state, message_id))

        self.write(fn)

    def set_pending(self, message_id: int) -> None:
        self.write(
            lambda c: c.execute(
                "UPDATE messages SET state = 'pending' WHERE id = ? AND state = 'failed'",
                (message_id,),
            )
        )

    def match_echo(
        self, platform: str, room_id: str, body: str, msg_ms: int, external_id: str
    ) -> int | None:
        """내가 보낸 메시지의 에코를 (방, 본문, ±30초)로 sent 행에 맞춘다."""

        def fn(c: sqlite3.Connection) -> int | None:
            if c.execute(
                "SELECT 1 FROM messages WHERE platform = ? AND room_id = ? AND external_id = ?",
                (platform, room_id, external_id),
            ).fetchone():
                return None
            row = c.execute(
                """
                SELECT id FROM messages
                WHERE platform = ? AND room_id = ? AND direction = 'out'
                  AND state = 'sent' AND external_id IS NULL AND body = ?
                  AND ABS(msg_ms - ?) <= ?
                ORDER BY id LIMIT 1
                """,
                (platform, room_id, body, msg_ms, ECHO_WINDOW_MS),
            ).fetchone()
            if row is None:
                return None
            c.execute(
                "UPDATE messages SET external_id = ?, state = 'delivered' WHERE id = ?",
                (external_id, row[0]),
            )
            c.execute(
                "UPDATE rooms SET last_seen_ext = ? WHERE platform = ? AND room_id = ?",
                (external_id, platform, room_id),
            )
            return row[0]

        return self.write(fn)

    def update_message_body(
        self, platform: str, room_id: str, external_id: str, body: str
    ) -> int | None:
        """수정된 메시지 본문 반영. 대상 행 id, 없으면 None."""

        def fn(c: sqlite3.Connection) -> int | None:
            row = c.execute(
                "UPDATE messages SET body = ? WHERE platform = ? AND room_id = ?"
                " AND external_id = ? RETURNING id",
                (body, platform, room_id, external_id),
            ).fetchone()
            return row[0] if row else None

        return self.write(fn)

    def get_message(self, message_id: int) -> dict[str, Any] | None:
        return _message_row(
            self._reader().execute("SELECT * FROM messages WHERE id = ?", (message_id,)).fetchone()
        )

    def list_messages(
        self, platform: str, room_id: str, before_id: int | None = None, limit: int = 50
    ) -> list[dict[str, Any]]:
        """오래된 순으로 최근 limit건. before_id가 있으면 그보다 이전 페이지."""
        sql = "SELECT * FROM messages WHERE platform = ? AND room_id = ?"
        params: list[Any] = [platform, room_id]
        if before_id is not None:
            sql += " AND id < ?"
            params.append(before_id)
        sql += " ORDER BY msg_ms DESC, id DESC LIMIT ?"
        params.append(limit)
        rows = self._reader().execute(sql, params).fetchall()
        return [_message_row(r) for r in reversed(rows)]  # type: ignore[misc]

    def count_messages(self, platform: str | None = None, room_id: str | None = None) -> int:
        sql, params = "SELECT COUNT(*) FROM messages", []
        if platform is not None:
            sql += " WHERE platform = ? AND room_id = ?"
            params = [platform, room_id]
        return self._reader().execute(sql, params).fetchone()[0]

    # ── 패킷 로그 ───────────────────────────────────────────
    def add_packet_log(
        self,
        direction: str,
        method: str,
        endpoint: str,
        status_code: int,
        latency_ms: int = 0,
        summary: str = "",
    ) -> None:
        self.write(
            lambda c: c.execute(
                "INSERT INTO packet_logs (direction, method, endpoint, status_code, latency_ms,"
                " summary, created_ms) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (direction, method, endpoint, status_code, latency_ms, summary, now_ms()),
            )
        )

    def list_packet_logs(self, limit: int = 100) -> list[dict[str, Any]]:
        rows = self._reader().execute(
            "SELECT * FROM packet_logs ORDER BY id DESC LIMIT ?", (limit,)
        )
        return [dict(r) for r in rows]

    # ── 미디어 ──────────────────────────────────────────────
    def add_media(
        self, message_id: int, idx: int, sha256: str, mime: str, size: int, path: str
    ) -> None:
        self.write(
            lambda c: c.execute(
                "INSERT INTO media_cache (message_id, idx, sha256, mime, bytes, path)"
                " VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT (message_id, idx) DO NOTHING",
                (message_id, idx, sha256, mime, size, path),
            )
        )

    def get_media(self, message_id: int, idx: int) -> dict[str, Any] | None:
        row = (
            self._reader()
            .execute(
                "SELECT * FROM media_cache WHERE message_id = ? AND idx = ?", (message_id, idx)
            )
            .fetchone()
        )
        return dict(row) if row else None
