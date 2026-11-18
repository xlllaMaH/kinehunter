"""Настоящие короткие mp4-ролики для части найденных видео (11.03).

Обычные «видео» мока это детерминированные случайные байты: файл скачивается и сверяется по
sha256, но смотреть его нельзя. Для страницы «Загрузки» нужны ролики, которые играет браузер.
Для доли найденных id (`MOCK_REAL_CLIP_RATIO`) мок отдаёт байты одного из роликов из `assets/`:
HLS-сегменты это срезы файла, и агент склеивает их обратно в тот же mp4, байт в байт.
"""

from functools import lru_cache
from pathlib import Path

ASSETS_DIR = Path(__file__).resolve().parent.parent / "assets"


@lru_cache
def clips() -> tuple[bytes, ...]:
    """Все ролики из assets/clip-*.mp4 по порядку имён."""
    return tuple(path.read_bytes() for path in sorted(ASSETS_DIR.glob("clip-*.mp4")))
