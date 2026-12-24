"""실행 설정. 시크릿 값은 로그·repr에 나오지 않게 한다."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

HOST = "127.0.0.1"  # 0.0.0.0에 바인딩하지 않는다.
DEFAULT_PORT = 8787
PROJECT_ROOT = Path(__file__).resolve().parents[2]


@dataclass
class Settings:
    data_dir: Path = PROJECT_ROOT / "data"
    port: int = DEFAULT_PORT
    # Iris 웹훅 HMAC 시크릿. None이면 토큰 금고에서 꺼내고, 없으면 새로 만들어 금고에 둔다.
    iris_secret: bytes | None = field(default=None, repr=False)
    # None이면 Windows DPAPI. 테스트에서만 다른 보호기를 넣는다.
    key_protector: Any = field(default=None, repr=False)
    # 테스트에서 텔레그램 API를 흉내 낼 httpx 전송 계층
    telegram_transport: Any = field(default=None, repr=False)
    session_ttl_s: int = 12 * 3600
    mock_reply_delay: float = 1.5
    mock_echo_delay: float = 0.3
    mock_ambient_interval: float | None = 45.0

    @property
    def db_path(self) -> Path:
        return self.data_dir / "messenger_hub.db"

    @property
    def vault_path(self) -> Path:
        return self.data_dir / "kms_vault.db"

    @property
    def media_dir(self) -> Path:
        return self.data_dir / "media"

    @property
    def allowed_hosts(self) -> frozenset[str]:
        return frozenset({f"127.0.0.1:{self.port}", f"localhost:{self.port}"})

    @property
    def allowed_origins(self) -> frozenset[str]:
        return frozenset(f"http://{h}" for h in self.allowed_hosts)

    @classmethod
    def from_env(cls) -> Settings:
        s = cls()
        if data_dir := os.environ.get("TM_DATA_DIR"):
            s.data_dir = Path(data_dir)
        if secret := os.environ.get("TM_IRIS_WEBHOOK_SECRET"):
            s.iris_secret = secret.encode()
        return s
