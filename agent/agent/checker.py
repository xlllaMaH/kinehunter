"""Классификация ответа на `/{id}/master.m3u8`: что это значит для элемента и стоит ли повторять.

Правила (инвариант проекта): 401 и 403 это `forbidden`, без повторов и без попыток обхода;
404 и 410 окончательное «нет»; 429 и 5xx временные, их повторяет рабочий цикл с паузой.
Статус 200 считается находкой только если тело похоже на HLS-плейлист: страница входа или
заглушка с кодом 200 не должна превращаться в «найденное видео».
"""

from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime

from shared.statuses import ItemStatus

from agent.target import TargetResponse

MAX_RETRY_AFTER_S = 120.0
PLAYLIST_MAGIC = "#EXTM3U"


@dataclass(frozen=True)
class Verdict:
    status: ItemStatus  # итоговый статус, если повторять не будем
    http_status: int
    retry: bool = False  # временный сбой: повторить после паузы
    retry_after_s: float | None = None  # пауза, которую просит сервер
    error: str | None = None


def parse_retry_after(value: str | None, *, now: datetime | None = None) -> float | None:
    """Секунды из `Retry-After` (число или дата), не больше потолка; мусор даёт None."""
    if value is None or not value.strip():
        return None
    text = value.strip()
    if text.isascii() and text.isdigit():
        return min(float(int(text)), MAX_RETRY_AFTER_S)
    try:
        moment = parsedate_to_datetime(text)
    except (TypeError, ValueError):
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    seconds = (moment - (now or datetime.now(UTC))).total_seconds()
    return min(max(seconds, 0.0), MAX_RETRY_AFTER_S)


def classify_manifest(response: TargetResponse) -> Verdict:
    status = response.status
    if status == 200:
        if response.text.lstrip("﻿ \t\r\n").startswith(PLAYLIST_MAGIC):
            return Verdict(ItemStatus.FOUND, status)
        return Verdict(ItemStatus.FAILED, status, error="the answer is not an HLS playlist")
    if status in {401, 403, 451}:
        return Verdict(ItemStatus.FORBIDDEN, status, error=f"access denied (HTTP {status})")
    if status in {404, 410}:
        return Verdict(ItemStatus.NOT_FOUND, status)
    if status == 429:
        retry_after = parse_retry_after(response.headers.get("retry-after"))
        return Verdict(
            ItemStatus.RATE_LIMITED,
            status,
            retry=True,
            retry_after_s=retry_after,
            error="rate limited (HTTP 429)",
        )
    if 500 <= status <= 599:
        retry_after = parse_retry_after(response.headers.get("retry-after"))
        return Verdict(
            ItemStatus.RETRY_WAIT,
            status,
            retry=True,
            retry_after_s=retry_after,
            error=f"server error (HTTP {status})",
        )
    return Verdict(ItemStatus.FAILED, status, error=f"unexpected HTTP status {status}")


def give_up(verdict: Verdict) -> Verdict:
    """Повторы кончились: временный сбой становится окончательным `failed`."""
    if not verdict.retry:
        return verdict
    return Verdict(ItemStatus.FAILED, verdict.http_status, error=verdict.error)
