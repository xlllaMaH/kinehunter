"""frontend/openapi.json (по нему строятся типы фронта) должен совпадать со схемой приложения."""

import json
from pathlib import Path

from coordinator.main import app

SNAPSHOT = Path(__file__).resolve().parents[2] / "frontend" / "openapi.json"


def test_frontend_openapi_snapshot_is_current() -> None:
    saved = json.loads(SNAPSHOT.read_text(encoding="utf-8"))
    assert saved == app.openapi(), "API изменился: выполни `make api-gen` и закоммить результат"
