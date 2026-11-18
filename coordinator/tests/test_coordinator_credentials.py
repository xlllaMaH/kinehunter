"""Шифрование доступа к серверам (9.10)."""

import pytest
from coordinator.config import Settings
from coordinator.credentials import CredentialsBox, CredentialsError
from cryptography.fernet import Fernet
from pydantic import ValidationError

DB_URL = "postgresql+asyncpg://user:s3cret-pass@localhost:5432/db"
SECRET = {"private_key": "-----BEGIN OPENSSH PRIVATE KEY-----\nabc\n", "passphrase": "p@ss word"}


def new_key() -> str:
    return Fernet.generate_key().decode()


def test_roundtrip_keeps_every_field() -> None:
    box = CredentialsBox(new_key())
    assert box.decrypt(box.encrypt(SECRET)) == SECRET


def test_ciphertext_has_no_plaintext_and_differs_every_time() -> None:
    box = CredentialsBox(new_key())
    first, second = box.encrypt(SECRET), box.encrypt(SECRET)
    assert first != second
    for part in ("OPENSSH", "abc", "p@ss"):
        assert part not in first


def test_wrong_key_gives_a_clear_error_without_leaking() -> None:
    token = CredentialsBox(new_key()).encrypt(SECRET)
    with pytest.raises(CredentialsError) as error:
        CredentialsBox(new_key()).decrypt(token)
    assert "p@ss" not in str(error.value)


def test_damaged_ciphertext_is_refused() -> None:
    box = CredentialsBox(new_key())
    token = box.encrypt(SECRET)
    with pytest.raises(CredentialsError):
        box.decrypt(token[:-4] + "AAAA")


def test_key_rotation_old_data_stays_readable() -> None:
    old, new = new_key(), new_key()
    token = CredentialsBox(old).encrypt(SECRET)
    rotated = CredentialsBox(f"{new},{old}")
    assert rotated.decrypt(token) == SECRET
    # новые записи шифруются первым ключом: одного нового ключа достаточно для них
    assert CredentialsBox(new).decrypt(rotated.encrypt(SECRET)) == SECRET


@pytest.mark.parametrize("bad", ["", " , ", "not-a-key", "short"])
def test_bad_keys_are_refused_without_echoing_them(bad: str) -> None:
    with pytest.raises(ValueError) as error:
        CredentialsBox(bad)
    assert bad.strip() not in str(error.value) or bad.strip() == ""


def test_settings_validate_the_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CREDENTIALS_KEY", raising=False)
    good = Settings(_env_file=None, database_url=DB_URL, credentials_key=new_key())  # type: ignore[call-arg]
    assert good.credentials_key is not None
    assert Settings(_env_file=None, database_url=DB_URL).credentials_key is None  # type: ignore[call-arg]
    empty = Settings(_env_file=None, database_url=DB_URL, credentials_key="  ")  # type: ignore[call-arg]
    assert empty.credentials_key is None  # пустое значение из .env.example значит «выключено»
    with pytest.raises(ValidationError):
        Settings(_env_file=None, database_url=DB_URL, credentials_key="oops")  # type: ignore[call-arg]
