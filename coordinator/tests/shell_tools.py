"""Запуск bash-скриптов из тестов (скрипты сертификата и сервера, этап 12)."""

import shutil
import subprocess
from pathlib import Path

GIT_BASH = r"C:\Program Files\Git\bin\bash.exe"


def find_bash() -> str | None:
    """bash с openssl (на Windows первым в PATH бывает bash от WSL без дистрибутива)."""
    for candidate in (shutil.which("bash"), GIT_BASH):
        if not candidate or not Path(candidate).exists():
            continue
        probe = subprocess.run(  # noqa: S603
            [candidate, "-c", "command -v openssl"], capture_output=True, check=False
        )
        if probe.returncode == 0:
            return candidate
    return None
