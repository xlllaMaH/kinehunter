"""Детерминированный каталог: по (seed, id) всегда один и тот же результат."""

import hashlib
from dataclasses import dataclass

from mock.config import Settings


@dataclass(frozen=True)
class Entry:
    video_id: int
    found: bool
    title: str
    size: int


def _unit(seed: int, video_id: int, salt: str) -> float:
    """Равномерное число в [0, 1), одинаковое для одинаковых (seed, id, salt)."""
    digest = hashlib.sha256(f"{seed}:{video_id}:{salt}".encode()).digest()
    return int.from_bytes(digest[:8], "big") / 2**64


def resolve(video_id: int, settings: Settings) -> Entry:
    if video_id < 0:
        raise ValueError("video_id must not be negative")
    found = _unit(settings.seed, video_id, "kind") < settings.found_ratio
    span = settings.max_size - settings.min_size + 1
    size = settings.min_size + int(_unit(settings.seed, video_id, "size") * span)
    return Entry(video_id=video_id, found=found, title=f"Video {video_id}", size=size)
