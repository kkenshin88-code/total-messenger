"""토큰 금고: 시크릿을 AES-256-GCM으로 암호화해 kms_vault.db에 저장한다.

- 데이터 키(DEK)는 실행할 때마다 금고에서 꺼내 메모리에만 둔다.
- DEK는 키 보호기로 감싸 저장한다. Windows에서는 DPAPI(현재 사용자)를 쓴다.
- DPAPI 키는 Windows 계정에 묶이므로 PC를 재설치하면 복구되지 않는다.
  금고에 든 시크릿은 모두 재발급할 수 있으므로 백업하지 않는다.
- 시크릿 값은 repr·로그·예외 메시지에 넣지 않는다.
"""

from __future__ import annotations

import os
import secrets
import sqlite3
import sys
import threading
from pathlib import Path
from typing import Protocol

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from .store import now_ms

_ENTROPY = b"total-messenger/kek/v1"


class VaultError(Exception):
    """금고를 열 수 없거나 복호화에 실패했다. 메시지에 시크릿을 넣지 않는다."""


class KeyProtector(Protocol):
    name: str

    def protect(self, data: bytes) -> bytes: ...
    def unprotect(self, blob: bytes) -> bytes: ...


class DpapiProtector:
    """Windows DPAPI(CryptProtectData, 현재 사용자 범위)."""

    name = "dpapi"

    def __init__(self) -> None:
        if sys.platform != "win32":
            raise VaultError("DPAPI는 Windows에서만 쓸 수 있습니다")
        import ctypes
        from ctypes import wintypes

        class Blob(ctypes.Structure):
            _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

        self._ctypes = ctypes
        self._Blob = Blob
        self._crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
        self._kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self._kernel32.LocalFree.argtypes = [ctypes.c_void_p]
        self._kernel32.LocalFree.restype = ctypes.c_void_p

    def _blob(self, data: bytes):
        buf = self._ctypes.create_string_buffer(data, len(data))
        return self._Blob(
            len(data), self._ctypes.cast(buf, self._ctypes.POINTER(self._ctypes.c_char))
        ), buf

    def _call(self, fn, data: bytes) -> bytes:
        ctypes = self._ctypes
        src, _keep = self._blob(data)
        ent, _keep2 = self._blob(_ENTROPY)
        out = self._Blob()
        CRYPTPROTECT_UI_FORBIDDEN = 0x1
        ok = fn(
            ctypes.byref(src), None, ctypes.byref(ent), None, None,
            CRYPTPROTECT_UI_FORBIDDEN, ctypes.byref(out),
        )  # fmt: skip
        if not ok:
            raise VaultError(f"DPAPI 호출 실패 (오류 {ctypes.get_last_error()})")
        try:
            return ctypes.string_at(out.pbData, out.cbData)
        finally:
            self._kernel32.LocalFree(out.pbData)

    def protect(self, data: bytes) -> bytes:
        return self._call(self._crypt32.CryptProtectData, data)

    def unprotect(self, blob: bytes) -> bytes:
        return self._call(self._crypt32.CryptUnprotectData, blob)


class StaticProtector:
    """테스트 전용: 고정 키로 DEK를 감싼다. 실제 실행에서는 쓰지 않는다."""

    name = "static-test"

    def __init__(self, key: bytes | None = None) -> None:
        self._aes = AESGCM(key or bytes(32))

    def protect(self, data: bytes) -> bytes:
        nonce = os.urandom(12)
        return nonce + self._aes.encrypt(nonce, data, b"kek")

    def unprotect(self, blob: bytes) -> bytes:
        try:
            return self._aes.decrypt(blob[:12], blob[12:], b"kek")
        except InvalidTag:
            raise VaultError("키 보호기로 DEK를 풀 수 없습니다") from None


def default_protector() -> KeyProtector:
    return DpapiProtector()


class Vault:
    def __init__(self, path: Path | str, protector: KeyProtector | None = None) -> None:
        self._protector = protector or default_protector()
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        self._conn.execute("PRAGMA journal_mode = WAL")
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS meta (
              key   TEXT PRIMARY KEY,
              value BLOB NOT NULL
            );
            CREATE TABLE IF NOT EXISTS secrets (
              key_id      TEXT PRIMARY KEY,
              nonce       BLOB NOT NULL,
              ciphertext  BLOB NOT NULL,
              updated_ms  INTEGER NOT NULL
            );
            """
        )
        self._aes = AESGCM(self._load_or_create_dek())

    def __repr__(self) -> str:
        return "Vault(<locked>)"

    def _load_or_create_dek(self) -> bytes:
        with self._lock:
            row = self._conn.execute("SELECT value FROM meta WHERE key = 'dek'").fetchone()
            prot = self._conn.execute("SELECT value FROM meta WHERE key = 'protector'").fetchone()
            if row is not None:
                if prot is not None and bytes(prot[0]).decode() != self._protector.name:
                    raise VaultError("금고를 만든 키 보호기와 지금 보호기가 다릅니다")
                try:
                    dek = self._protector.unprotect(bytes(row[0]))
                except VaultError:
                    raise
                except Exception:  # noqa: BLE001 - 보호기 오류를 금고 오류로 통일
                    raise VaultError(
                        "DEK를 풀 수 없습니다 (다른 Windows 계정이거나 손상됨)"
                    ) from None
                if len(dek) != 32:
                    raise VaultError("DEK 길이가 올바르지 않습니다")
                return dek
            dek = secrets.token_bytes(32)
            self._conn.execute("BEGIN IMMEDIATE")
            self._conn.execute(
                "INSERT INTO meta (key, value) VALUES ('dek', ?), ('protector', ?)",
                (self._protector.protect(dek), self._protector.name.encode()),
            )
            self._conn.execute("COMMIT")
            return dek

    def put(self, key_id: str, value: bytes) -> None:
        nonce = os.urandom(12)
        ct = self._aes.encrypt(nonce, value, key_id.encode())
        with self._lock:
            self._conn.execute(
                "INSERT INTO secrets (key_id, nonce, ciphertext, updated_ms) VALUES (?, ?, ?, ?)"
                " ON CONFLICT (key_id) DO UPDATE SET nonce = excluded.nonce,"
                " ciphertext = excluded.ciphertext, updated_ms = excluded.updated_ms",
                (key_id, nonce, ct, now_ms()),
            )

    def get(self, key_id: str) -> bytes | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT nonce, ciphertext FROM secrets WHERE key_id = ?", (key_id,)
            ).fetchone()
        if row is None:
            return None
        try:
            return self._aes.decrypt(bytes(row[0]), bytes(row[1]), key_id.encode())
        except InvalidTag:
            raise VaultError(f"시크릿 '{key_id}'를 복호화할 수 없습니다") from None

    def get_or_create(self, key_id: str, size: int = 32) -> bytes:
        value = self.get(key_id)
        if value is None:
            value = secrets.token_bytes(size)
            self.put(key_id, value)
        return value

    def delete(self, key_id: str) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM secrets WHERE key_id = ?", (key_id,))

    def has(self, key_id: str) -> bool:
        with self._lock:
            return (
                self._conn.execute("SELECT 1 FROM secrets WHERE key_id = ?", (key_id,)).fetchone()
                is not None
            )

    def close(self) -> None:
        with self._lock:
            self._conn.close()
