from datetime import UTC, datetime, timedelta
from email.utils import format_datetime

import httpx
import pytest
from agent.checker import (
    MAX_RETRY_AFTER_S,
    Verdict,
    classify_manifest,
    give_up,
    parse_retry_after,
)
from agent.target import TargetResponse
from shared.statuses import ItemStatus

PLAYLIST = "#EXTM3U\n#EXT-X-VERSION:6\n"


def response(status: int, body: str = "", **headers: str) -> TargetResponse:
    return TargetResponse(
        status, "http://mock:8001/1/master.m3u8", httpx.Headers(headers), body.encode()
    )


# --- статусы --------------------------------------------------------------------------------


def test_a_playlist_with_200_is_a_find() -> None:
    assert classify_manifest(response(200, PLAYLIST)) == Verdict(ItemStatus.FOUND, 200)


@pytest.mark.parametrize("body", ["﻿#EXTM3U\n", "  \n#EXTM3U\n", "#EXTM3U"])
def test_a_playlist_with_a_bom_or_leading_blanks_is_still_a_find(body: str) -> None:
    assert classify_manifest(response(200, body)).status is ItemStatus.FOUND


@pytest.mark.parametrize("body", ["", "<html>please log in</html>", "OK", "{}", "x#EXTM3U"])
def test_a_200_that_is_not_a_playlist_is_not_a_find(body: str) -> None:
    verdict = classify_manifest(response(200, body))
    assert verdict.status is ItemStatus.FAILED and not verdict.retry
    assert "not an HLS playlist" in (verdict.error or "")


@pytest.mark.parametrize("status", [401, 403, 451])
def test_access_denied_is_forbidden_and_never_retried(status: int) -> None:
    verdict = classify_manifest(response(status))
    assert verdict.status is ItemStatus.FORBIDDEN
    assert verdict.http_status == status
    assert not verdict.retry and verdict.retry_after_s is None


@pytest.mark.parametrize("status", [404, 410])
def test_a_missing_video_is_final(status: int) -> None:
    verdict = classify_manifest(response(status))
    assert verdict == Verdict(ItemStatus.NOT_FOUND, status)


def test_429_is_a_temporary_failure_with_the_pause_the_server_asks_for() -> None:
    verdict = classify_manifest(response(429, **{"retry-after": "7"}))
    assert verdict.status is ItemStatus.RATE_LIMITED
    assert verdict.retry and verdict.retry_after_s == 7.0


def test_429_without_retry_after_has_no_pause_of_its_own() -> None:
    verdict = classify_manifest(response(429))
    assert verdict.retry and verdict.retry_after_s is None


@pytest.mark.parametrize("status", [500, 502, 503, 504, 599])
def test_server_errors_are_temporary(status: int) -> None:
    verdict = classify_manifest(response(status))
    assert verdict.status is ItemStatus.RETRY_WAIT and verdict.retry


@pytest.mark.parametrize("status", [204, 301, 304, 400, 405, 418])
def test_other_statuses_are_a_final_failure(status: int) -> None:
    verdict = classify_manifest(response(status))
    assert verdict.status is ItemStatus.FAILED and not verdict.retry
    assert str(status) in (verdict.error or "")


def test_403_with_a_body_that_looks_like_a_playlist_is_still_forbidden() -> None:
    assert classify_manifest(response(403, PLAYLIST)).status is ItemStatus.FORBIDDEN


# --- повторы кончились ----------------------------------------------------------------------


def test_giving_up_turns_a_temporary_failure_into_failed() -> None:
    verdict = give_up(classify_manifest(response(503)))
    assert verdict.status is ItemStatus.FAILED and not verdict.retry
    assert verdict.http_status == 503 and "503" in (verdict.error or "")


def test_giving_up_keeps_final_verdicts_as_they_are() -> None:
    for status in (200, 403, 404):
        verdict = classify_manifest(response(status, PLAYLIST))
        assert give_up(verdict) == verdict


# --- Retry-After ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "seconds"), [("0", 0.0), ("5", 5.0), (" 30 ", 30.0), ("120", 120.0)]
)
def test_retry_after_in_seconds(value: str, seconds: float) -> None:
    assert parse_retry_after(value) == seconds


def test_retry_after_is_capped() -> None:
    assert parse_retry_after("86400") == MAX_RETRY_AFTER_S


def test_retry_after_as_a_date_is_converted_to_seconds_from_now() -> None:
    now = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)
    assert parse_retry_after(format_datetime(now + timedelta(seconds=45)), now=now) == 45.0
    assert parse_retry_after(format_datetime(now - timedelta(seconds=45)), now=now) == 0.0
    assert parse_retry_after(format_datetime(now + timedelta(days=2)), now=now) == MAX_RETRY_AFTER_S


@pytest.mark.parametrize("value", [None, "", "  ", "soon", "-5", "1.5", "٣", "Mon, 99 Foo 2026"])
def test_a_garbled_retry_after_is_ignored(value: str | None) -> None:
    assert parse_retry_after(value) is None


def test_the_real_site_answers_a_missing_id_with_a_plain_404_text() -> None:
    # проба 2026-11-01: несуществующий id даёт 404 с этим текстом и на страницу, и на манифест
    verdict = classify_manifest(response(404, "404 page not found\n"))
    assert verdict == Verdict(ItemStatus.NOT_FOUND, 404)
