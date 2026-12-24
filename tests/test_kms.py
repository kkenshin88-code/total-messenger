import sqlite3
import sys

import pytest

from total_messenger.kms import DpapiProtector, StaticProtector, Vault, VaultError


def test_roundtrip_and_reopen(tmp_path):
    path = tmp_path / "kms_vault.db"
    v = Vault(path, StaticProtector())
    v.put("telegram_token", b"secret-value")
    assert v.get("telegram_token") == b"secret-value"
    assert v.get("missing") is None
    v.close()

    v2 = Vault(path, StaticProtector())
    assert v2.get("telegram_token") == b"secret-value"
    v2.delete("telegram_token")
    assert not v2.has("telegram_token")
    v2.close()


def test_ciphertext_does_not_contain_plaintext(tmp_path):
    path = tmp_path / "kms_vault.db"
    v = Vault(path, StaticProtector())
    v.put("k", b"PLAINTEXT-MARKER")
    v.close()
    assert b"PLAINTEXT-MARKER" not in path.read_bytes()


def test_wrong_key_protector_cannot_open(tmp_path):
    path = tmp_path / "kms_vault.db"
    Vault(path, StaticProtector(b"\x01" * 32)).close()
    with pytest.raises(VaultError):
        Vault(path, StaticProtector(b"\x02" * 32))


def test_tampered_ciphertext_is_rejected(tmp_path):
    path = tmp_path / "kms_vault.db"
    v = Vault(path, StaticProtector())
    v.put("k", b"value")
    v.close()
    conn = sqlite3.connect(path)
    conn.execute("UPDATE secrets SET ciphertext = X'00112233445566778899aabbccddeeff0011'")
    conn.commit()
    conn.close()
    v = Vault(path, StaticProtector())
    with pytest.raises(VaultError) as exc:
        v.get("k")
    assert "value" not in str(exc.value)
    v.close()


def test_repr_hides_secrets(tmp_path):
    v = Vault(tmp_path / "kms_vault.db", StaticProtector())
    assert repr(v) == "Vault(<locked>)"
    v.close()


@pytest.mark.skipif(sys.platform != "win32", reason="DPAPI는 Windows 전용")
def test_dpapi_roundtrip(tmp_path):
    p = DpapiProtector()
    blob = p.protect(b"data-key")
    assert blob != b"data-key"
    assert p.unprotect(blob) == b"data-key"
    v = Vault(tmp_path / "kms_vault.db", p)
    v.put("x", b"y")
    v.close()
    assert Vault(tmp_path / "kms_vault.db", DpapiProtector()).get("x") == b"y"
