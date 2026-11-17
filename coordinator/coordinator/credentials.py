"""Шифрование доступа к серверам (9.10): пароли и SSH-ключи лежат в БД только зашифрованными.

Fernet из `cryptography`: AES-128-CBC + HMAC-SHA256, у каждого значения своя метка времени и
случайный вектор, подделку шифртекста распознаёт. Ключ `CREDENTIALS_KEY` живёт в окружении
координатора, в БД и в браузер он не попадает. Ключей может быть несколько через запятую: первый
шифрует, любой расшифровывает, поэтому ключ меняют без потери сохранённых данных.
"""

import json
from typing import Any

from cryptography.fernet import Fernet, InvalidToken, MultiFernet


class CredentialsError(Exception):
    """Ключ не подходит или шифртекст повреждён. Текст не содержит ни ключа, ни данных."""


def parse_keys(raw: str) -> list[Fernet]:
    parts = [part.strip() for part in raw.split(",") if part.strip()]
    if not parts:
        raise ValueError("CREDENTIALS_KEY must contain at least one key")
    try:
        return [Fernet(part.encode()) for part in parts]
    except (ValueError, TypeError):
        # без текста исходной ошибки: в нём может оказаться кусок ключа
        raise ValueError(
            "CREDENTIALS_KEY must be Fernet keys (32 url-safe base64 bytes), "
            'generate: python -c "from cryptography.fernet import Fernet; '
            'print(Fernet.generate_key().decode())"'
        ) from None


def validate_key(raw: str) -> None:
    parse_keys(raw)


class CredentialsBox:
    def __init__(self, raw_keys: str) -> None:
        self._fernet = MultiFernet(parse_keys(raw_keys))

    def encrypt(self, secret: dict[str, Any]) -> str:
        """Словарь (`password` или `private_key` с `passphrase`) в строку для столбца БД."""
        payload = json.dumps(secret, separators=(",", ":")).encode()
        return self._fernet.encrypt(payload).decode()

    def decrypt(self, token: str) -> dict[str, Any]:
        try:
            payload = self._fernet.decrypt(token.encode())
        except InvalidToken:
            raise CredentialsError(
                "cannot decrypt the stored server access: CREDENTIALS_KEY changed or data damaged"
            ) from None
        result = json.loads(payload)
        if not isinstance(result, dict):
            raise CredentialsError("stored server access has an unexpected format")
        return result
