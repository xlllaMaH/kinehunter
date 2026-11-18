"""Дописывает в .env недостающие секреты хранилища Garage (make s3-env). Значения не печатает.

Существующие строки не трогает; ничего не делает, если все переменные уже есть.
"""

from __future__ import annotations

import secrets
from pathlib import Path

GENERATORS = {
    "GARAGE_RPC_SECRET": lambda: secrets.token_hex(32),
    "GARAGE_ADMIN_TOKEN": lambda: secrets.token_urlsafe(32),
    # Формат ключа Garage: GK + 24 hex, секрет 64 hex
    "S3_AGENT_KEY_ID": lambda: "GK" + secrets.token_hex(12),
    "S3_AGENT_SECRET": lambda: secrets.token_hex(32),
    "S3_READ_KEY_ID": lambda: "GK" + secrets.token_hex(12),
    "S3_READ_SECRET": lambda: secrets.token_hex(32),
}


def main() -> None:
    path = Path(".env")
    text = path.read_text(encoding="utf-8") if path.exists() else ""
    present = {
        line.split("=", 1)[0].strip()
        for line in text.splitlines()
        if "=" in line and not line.lstrip().startswith("#")
    }
    # Пустое значение (как в .env.example) считается отсутствующим: такую строку заменяем новой
    blank = {line.strip() for line in text.splitlines()}
    empty = {name for name in GENERATORS if f"{name}=" in blank}
    missing = [name for name in GENERATORS if name not in present or name in empty]
    if not missing:
        print("все секреты хранилища уже есть в .env")  # noqa: T201
        return
    text = "\n".join(
        line for line in text.splitlines() if line.strip() not in {f"{n}=" for n in empty}
    )
    lines = ["", "# Хранилище Garage (этап 11): создано make s3-env, не публикуй"]
    lines += [f"{name}={GENERATORS[name]()}" for name in missing]
    path.write_text(text.rstrip("\n") + "\n" + "\n".join(lines) + "\n", encoding="utf-8")
    print("добавлено в .env:", ", ".join(missing))  # noqa: T201


if __name__ == "__main__":
    main()
