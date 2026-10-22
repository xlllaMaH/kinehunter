"""Учёт запросов к мок-сервису: сколько раз запрошен каждый id и с каким статусом."""

import re
from collections import Counter
from threading import Lock

from starlette.types import ASGIApp, Message, Receive, Scope, Send

# /123 — страница, /media/123/video.mp4 — файл
_PATH = re.compile(r"/(?:media/(?P<file_id>\d+)/video\.mp4|(?P<page_id>\d+))", re.ASCII)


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
        match = _PATH.fullmatch(scope["path"]) if scope["type"] == "http" else None
        if match is None:
            await self.app(scope, receive, send)
            return
        if match["file_id"] is not None:
            video_id = int(match["file_id"])
            kind = "file_head" if scope["method"] == "HEAD" else "file"
        else:
            video_id, kind = int(match["page_id"]), "page"

        async def send_with_stats(message: Message) -> None:
            if message["type"] == "http.response.start":
                STATS.record(video_id, kind, message["status"])
            await send(message)

        await self.app(scope, receive, send_with_stats)
