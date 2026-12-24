"""허브 PIN 잠금. PIN 해시(scrypt)는 토큰 금고에 암호화해 둔다."""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
import time

from .kms import Vault

PIN_KEY = "hub_pin"
_PIN_RE = re.compile(r"\d{4,12}")
MAX_FAILURES = 5
BASE_LOCKOUT_S = 60


class PinError(Exception):
    def __init__(self, code: str, retry_after: int = 0) -> None:
        super().__init__(code)
        self.code = code
        self.retry_after = retry_after


def _hash(pin: str, salt: bytes) -> bytes:
    return hashlib.scrypt(pin.encode(), salt=salt, n=2**14, r=8, p=1, dklen=32)


class PinManager:
    def __init__(self, vault: Vault, clock=time.monotonic) -> None:
        self._vault = vault
        self._clock = clock
        self._failures = 0
        self._locked_until = 0.0

    def is_set(self) -> bool:
        return self._vault.has(PIN_KEY)

    @staticmethod
    def validate_format(pin: str) -> None:
        if not isinstance(pin, str) or not _PIN_RE.fullmatch(pin):
            raise PinError("pin_format")

    def setup(self, pin: str) -> None:
        if self.is_set():
            raise PinError("pin_already_set")
        self.validate_format(pin)
        salt = secrets.token_bytes(16)
        record = {"v": 1, "salt": salt.hex(), "hash": _hash(pin, salt).hex()}
        self._vault.put(PIN_KEY, json.dumps(record).encode())

    def verify(self, pin: str) -> None:
        now = self._clock()
        if now < self._locked_until:
            raise PinError("locked_out", int(self._locked_until - now) + 1)
        raw = self._vault.get(PIN_KEY)
        if raw is None:
            raise PinError("pin_not_set")
        record = json.loads(raw)
        ok = isinstance(pin, str) and hmac.compare_digest(
            _hash(pin, bytes.fromhex(record["salt"])), bytes.fromhex(record["hash"])
        )
        if ok:
            self._failures = 0
            return
        self._failures += 1
        if self._failures >= MAX_FAILURES:
            # 5회 틀릴 때마다 잠금 시간을 두 배로 늘린다(최대 1시간).
            exponent = self._failures // MAX_FAILURES - 1
            wait = min(BASE_LOCKOUT_S * 2**exponent, 3600)
            self._locked_until = now + wait
            raise PinError("locked_out", wait)
        raise PinError("pin_wrong")
