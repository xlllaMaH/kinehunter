"""Учёт запросов к мок-сервису: сколько раз запрошен каждый id и с каким статусом."""

import re
from collections import Counter
from threading import Lock

from starlette.types import ASGIApp, Message, Receive, Scope, Send

from mock.config import Settings, get_settings
from mock.domain.ids import MAX_VIDEO_ID, id_from_slug, id_from_uuid

# Виды запросов в статистике: page (число или короткий адрес), manifest, media_playlist, segment
_PAGE = re.compile(r"/(?P<key>[^/]+)", re.ASCII)
_STREAM = re.compile(
    r"/(?P<key>[^/]+)/(?:(?P<manifest>master\.m3u8)|(?P<playlist>media\.m3u8)|seg/\d+/\d+\.ts)",
    re.ASCII,
)


def _id_from_key(key: str, settings: Settings) -> int | None:
    """Числовой id по числу, короткому адресу или uuid; None, если ключ чужой."""
    if key.isdigit():
        video_id = int(key)
        return video_id if video_id <= MAX_VIDEO_ID else None
    video_id = id_from_slug(settings.seed, key)
    # id 0 в Python ложен, поэтому не `or`: нулевое видео не должно пропадать из статистики
    return video_id if video_id is not None else id_from_uuid(settings.seed, key)


def classify(path: str, settings: Settings) -> tuple[int, str] | None:
    """(id, вид запроса) для путей мока, которые учитываются, иначе None."""
    if (match := _STREAM.fullmatch(path)) is not None:
        kind = (
            "manifest"
            if match["manifest"]
            else "media_playlist"
            if match["playlist"]
            else "segment"
        )
    elif (match := _PAGE.fullmatch(path)) is not None:
        kind = "page"
    else:
        return None
    video_id = _id_from_key(match["key"], settings)
    return None if video_id is None else (video_id, kind)


class Stats:
    def __init__(self) -> None:
        self._lock = Lock()
        self._counts: dict[int, Counter[tuple[str, int]]] = {}

    def record(self, video_id: int, kind: str, status: int) -> None:
        with self._lock:
            self._counts.setdefault(video_id, Counter())[(kind, status)] += 1

    def snapshot(self) -> dict[str, object]:
        with self._lock:
            ids: dict[str, dict[str, dict[str, int]]] = {}
            total = 0
            for video_id, counter in sorted(self._counts.items()):
                per_id = ids.setdefault(str(video_id), {})
                for (kind, status), count in sorted(counter.items()):
                    per_id.setdefault(kind, {})[str(status)] = count
                    total += count
            return {"total": total, "ids": ids}

    def reset(self) -> None:
        with self._lock:
            self._counts.clear()


STATS = Stats()


class StatsMiddleware:
    """ASGI-middleware: записывает статус ответа в момент его начала (обрывы тоже считаются)."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        target = None
        if scope["type"] == "http":
            # настройки берутся как у ручек (в тестах их подменяет dependency_overrides)
            settings = scope["app"].dependency_overrides.get(get_settings, get_settings)()
            target = classify(scope["path"], settings)
        if target is None:
            await self.app(scope, receive, send)
            return
        video_id, kind = target

        async def send_with_stats(message: Message) -> None:
            if message["type"] == "http.response.start":
                STATS.record(video_id, kind, message["status"])
            await send(message)

        await self.app(scope, receive, send_with_stats)
