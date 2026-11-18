"""Детерминированный каталог: по (seed, id) всегда один и тот же результат."""

import hashlib
from dataclasses import dataclass
from enum import StrEnum

from mock.config import Settings
from mock.domain.clips import clips

# Доли исходов помимо найденных (доля найденных задаётся Settings.found_ratio).
FORBIDDEN_RATIO = 0.005
UNAUTHORIZED_RATIO = 0.002
NO_DOWNLOAD_RATIO = 0.01

# Доля id с «хитрым» названием, на котором агент не должен ломаться.
TRICKY_TITLE_RATIO = 0.2
TRICKY_TITLES: tuple[str, ...] = (
    "Урок 1: Введение в программирование",  # кириллица
    "日本語のタイトル 🎬 видео",  # CJK и эмодзи
    "../../../etc/passwd",  # выход из каталога (POSIX)
    "..\\..\\Windows\\System32\\config",  # выход из каталога (Windows)
    "/absolute/path/video.mp4",
    "line1\nline2\r\nline3\x00after-null\x1b[31mred",  # управляющие символы
    "CON",  # зарезервированное имя Windows
    "<script>alert('xss')</script> & \"quotes\" 'single'",  # HTML и кавычки
    " .hidden. ",  # ведущие и хвостовые пробелы и точки
    "Очень длинное название " * 15,  # больше 300 символов
)


class Outcome(StrEnum):
    FOUND = "found"  # страница со ссылкой на файл
    FORBIDDEN = "forbidden"  # 403
    UNAUTHORIZED = "unauthorized"  # 401
    NO_DOWNLOAD = "no_download"  # страница есть, ссылки на файл нет
    NOT_FOUND = "not_found"  # 404


@dataclass(frozen=True)
class Entry:
    video_id: int
    outcome: Outcome
    title: str
    size: int
    clip: int | None = None  # номер настоящего ролика (clips.py) или None: случайные байты

    @property
    def found(self) -> bool:
        return self.outcome is Outcome.FOUND


def _unit(seed: int, video_id: int, salt: str) -> float:
    """Равномерное число в [0, 1), одинаковое для одинаковых (seed, id, salt)."""
    digest = hashlib.sha256(f"{seed}:{video_id}:{salt}".encode()).digest()
    return int.from_bytes(digest[:8], "big") / 2**64


def _outcome(u: float, found_ratio: float) -> Outcome:
    """Исход по числу u: отрезки [0, 1) идут подряд в порядке перечисления ниже."""
    edge = 0.0
    for outcome, ratio in (
        (Outcome.FOUND, found_ratio),
        (Outcome.FORBIDDEN, FORBIDDEN_RATIO),
        (Outcome.UNAUTHORIZED, UNAUTHORIZED_RATIO),
        (Outcome.NO_DOWNLOAD, NO_DOWNLOAD_RATIO),
    ):
        edge += ratio
        if u < edge:
            return outcome
    return Outcome.NOT_FOUND


def _title(seed: int, video_id: int) -> str:
    if _unit(seed, video_id, "tricky") >= TRICKY_TITLE_RATIO:
        return f"Video {video_id}"
    pick = int(_unit(seed, video_id, "title") * len(TRICKY_TITLES))
    return TRICKY_TITLES[pick]


def resolve(video_id: int, settings: Settings) -> Entry:
    if video_id < 0:
        raise ValueError("video_id must not be negative")
    outcome = _outcome(_unit(settings.seed, video_id, "kind"), settings.found_ratio)
    span = settings.max_size - settings.min_size + 1
    size = settings.min_size + int(_unit(settings.seed, video_id, "size") * span)
    title = _title(settings.seed, video_id)
    clip = _clip_index(video_id, outcome, settings)
    if clip is not None:
        size = len(clips()[clip])
    return Entry(video_id=video_id, outcome=outcome, title=title, size=size, clip=clip)


def _clip_index(video_id: int, outcome: Outcome, settings: Settings) -> int | None:
    """Номер настоящего ролика для найденного видео из доли `real_clip_ratio`, иначе None."""
    available = clips()
    if outcome is not Outcome.FOUND or not available or settings.real_clip_ratio <= 0:
        return None
    if _unit(settings.seed, video_id, "clip") >= settings.real_clip_ratio:
        return None
    return int(_unit(settings.seed, video_id, "clipkind") * len(available))
