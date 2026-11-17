"""Выгрузить OpenAPI координатора в frontend/openapi.json (7.02).

Схему строит само приложение FastAPI без запуска стенда, базы и Redis. Запуск из каталога
coordinator: `uv run python ../scripts/dump_openapi.py` (его делает `make api-gen`). Тест
`test_openapi_snapshot` следит, чтобы файл не отставал от кода API.
"""

import json
import sys
from pathlib import Path

from coordinator.main import app

TARGET = Path(__file__).resolve().parents[1] / "frontend" / "openapi.json"


def render() -> str:
    return json.dumps(app.openapi(), indent=2, ensure_ascii=False) + "\n"


def main() -> int:
    TARGET.write_text(render(), encoding="utf-8", newline="\n")
    sys.stdout.write(f"written {TARGET}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
