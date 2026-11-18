"""Проверка, что логи в Loki не содержат секретов (8.06, как проверка 6.26).

Читает логи сервисов стенда за последние часы из Loki (через контейнер prometheus, у него есть
wget, а Loki наружу не опубликован) и ищет в них значения секретов из `.env` и шаблоны вроде
Bearer-заголовка, JWT, токена агента и пароля в адресе подключения. Сами значения секретов не
печатаются: только числа совпадений. Код выхода 1, если что-то нашлось.

Запуск: `uv run python scripts/check_log_secrets.py [часы]`, стенд с профилем observability.
"""

import json
import re
import subprocess
import sys
import time
import urllib.parse
from pathlib import Path

ENV_FILE = Path(__file__).resolve().parents[1] / ".env"
SECRET_KEYS = ("JWT_SECRET", "AGENT_ENROLLMENT_KEY", "POSTGRES_PASSWORD", "GRAFANA_ADMIN_PASSWORD")
MIN_SECRET_LENGTH = 6
SERVICES = (
    "coordinator",
    "migrate",
    "worker-01",
    "worker-02",
    "worker-03",
    "proxy",
    "web",
    "postgres",
    "redis",
    "alloy",
    "loki",
    "prometheus",
    "grafana",
)
PATTERNS = {
    "bearer": re.compile(r"(?i)bearer\s+[A-Za-z0-9._~+/=-]{8,}"),
    "jwt": re.compile(r"eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\."),
    "agent_token": re.compile(r"\b\d+\.[A-Za-z0-9_-]{32,}\b"),
    "url_password": re.compile(r"://[^\s:/@]+:[^\s@*]+@"),
}


def read_secrets() -> dict[str, str]:
    found: dict[str, str] = {}
    for raw in ENV_FILE.read_text(encoding="utf-8").splitlines():
        key, _, value = raw.strip().partition("=")
        if key in SECRET_KEYS and len(value) >= MIN_SECRET_LENGTH:
            found[key] = value
    return found


def loki_lines(service: str, hours: int) -> list[str]:
    now = time.time_ns()
    query = urllib.parse.urlencode(
        {
            "query": f'{{service="{service}"}}',
            "limit": 5000,
            "start": now - hours * 3600 * 10**9,
            "end": now,
        }
    )
    out = subprocess.run(
        [
            "docker",
            "compose",
            "exec",
            "-T",
            "prometheus",
            "wget",
            "-q",
            "-O",
            "-",
            f"http://loki:3100/loki/api/v1/query_range?{query}",
        ],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    return [line for r in json.loads(out)["data"]["result"] for _, line in r["values"]]


def main() -> int:
    hours = int(sys.argv[1]) if len(sys.argv) > 1 else 3
    secrets = read_secrets()
    scanned = 0
    hits: dict[str, int] = {name: 0 for name in [*secrets, *PATTERNS]}
    for service in SERVICES:
        for line in loki_lines(service, hours):
            scanned += 1
            for name, value in secrets.items():
                hits[name] += value in line
            for name, pattern in PATTERNS.items():
                hits[name] += bool(pattern.search(line))
    sys.stdout.write(f"lines scanned: {scanned}\n")
    for name, count in hits.items():
        sys.stdout.write(f"  {name}: {count}\n")
    return 1 if any(hits.values()) else 0


if __name__ == "__main__":
    sys.exit(main())
