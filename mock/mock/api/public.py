"""Публичные ручки мока: страница видео, файл (GET, HEAD, Range) и проверка живости."""

from typing import Annotated

from fastapi import APIRouter, Depends, Header, Request
from fastapi.responses import HTMLResponse, PlainTextResponse, Response, StreamingResponse

from mock.api.pages import MIME_TYPE, render_page
from mock.config import Settings, get_settings
from mock.domain.catalog import Entry, Outcome, resolve
from mock.domain.content import expected_sha256, iter_content
from mock.domain.hls import (
    PLAYLIST_MIME,
    SEGMENT_MIME,
    master_playlist,
    media_playlist,
    segment_bounds,
    variant,
)
from mock.domain.ids import id_from_uuid
from mock.domain.ranges import RangeNotSatisfiableError, parse_range

router = APIRouter()

SettingsDep = Annotated[Settings, Depends(get_settings)]


def _error_response(entry: Entry) -> Response | None:
    """Ответ для исходов без страницы: 403, 401, 404. Для остальных None."""
    match entry.outcome:
        case Outcome.FORBIDDEN:
            return PlainTextResponse("forbidden", status_code=403)
        case Outcome.UNAUTHORIZED:
            return PlainTextResponse(
                "unauthorized", status_code=401, headers={"WWW-Authenticate": "Bearer"}
            )
        case Outcome.NOT_FOUND:
            return PlainTextResponse("not found", status_code=404)
    return None


def _file_error_response(entry: Entry) -> Response | None:
    """Ответ, если файла нет: как у страницы, плюс 404 для видео без ссылки на скачивание."""
    if entry.outcome is Outcome.NO_DOWNLOAD:
        return PlainTextResponse("not found", status_code=404)
    return _error_response(entry)


def _file_headers(settings: Settings, entry: Entry) -> dict[str, str]:
    return {
        "ETag": f'"{expected_sha256(settings.seed, entry.video_id, entry.size)}"',
        "Accept-Ranges": "bytes",
    }


@router.get("/_health")
async def health() -> dict[str, str]:
    return {"status": "ok"}


@router.get("/{video_id:int}")
async def video_page(video_id: int, request: Request, settings: SettingsDep) -> Response:
    entry = resolve(video_id, settings)
    # FOUND и NO_DOWNLOAD: страница есть
    return _error_response(entry) or HTMLResponse(render_page(entry, str(request.base_url)))


@router.get("/media/{video_id:int}/video.mp4")
async def video_file(
    video_id: int,
    settings: SettingsDep,
    range_header: Annotated[str | None, Header(alias="Range")] = None,
) -> Response:
    entry = resolve(video_id, settings)
    if (error := _file_error_response(entry)) is not None:
        return error
    headers = _file_headers(settings, entry)
    try:
        byte_range = parse_range(range_header, entry.size)
    except RangeNotSatisfiableError:
        headers["Content-Range"] = f"bytes */{entry.size}"
        return Response(status_code=416, headers=headers)
    if byte_range is None:
        headers["Content-Length"] = str(entry.size)
        return StreamingResponse(
            iter_content(settings.seed, video_id, entry.size), media_type=MIME_TYPE, headers=headers
        )
    first, last = byte_range
    headers["Content-Range"] = f"bytes {first}-{last}/{entry.size}"
    headers["Content-Length"] = str(last - first + 1)
    return StreamingResponse(
        iter_content(settings.seed, video_id, entry.size, offset=first, length=last - first + 1),
        status_code=206,
        media_type=MIME_TYPE,
        headers=headers,
    )


@router.head("/media/{video_id:int}/video.mp4")
async def video_file_head(video_id: int, settings: SettingsDep) -> Response:
    entry = resolve(video_id, settings)
    if (error := _file_error_response(entry)) is not None:
        return error
    headers = _file_headers(settings, entry) | {
        "Content-Length": str(entry.size),
        "Content-Type": MIME_TYPE,
    }
    return Response(status_code=200, headers=headers)


def _entry_by_key(key: str, settings: Settings) -> Entry | None:
    """Видео по числовому id или по uuid из адреса манифеста; None, если ключ не наш."""
    if key.isascii() and key.isdigit():
        return resolve(int(key), settings)
    video_id = id_from_uuid(settings.seed, key)
    return None if video_id is None else resolve(video_id, settings)


def _hls_entry(key: str, settings: Settings) -> Entry | Response:
    """Видео с HLS-потоком или готовый ответ с ошибкой (как у страницы, плюс 404 без файла)."""
    entry = _entry_by_key(key, settings)
    if entry is None:
        return PlainTextResponse("not found", status_code=404)
    return _file_error_response(entry) or entry


@router.get("/{key}/master.m3u8")
async def master(key: str, settings: SettingsDep) -> Response:
    entry = _hls_entry(key, settings)
    if isinstance(entry, Response):
        return entry
    return PlainTextResponse(master_playlist(), media_type=PLAYLIST_MIME)


@router.get("/{key}/media.m3u8")
async def media(key: str, quality: int, settings: SettingsDep) -> Response:
    entry = _hls_entry(key, settings)
    if isinstance(entry, Response):
        return entry
    chosen = variant(quality, entry.size)
    if chosen is None:
        return PlainTextResponse("not found", status_code=404)
    text = media_playlist(quality, chosen.size, settings.segment_bytes, settings.segment_seconds)
    return PlainTextResponse(text, media_type=PLAYLIST_MIME)


@router.get("/{key}/seg/{quality}/{index}.ts")
async def segment(key: str, quality: int, index: int, settings: SettingsDep) -> Response:
    entry = _hls_entry(key, settings)
    if isinstance(entry, Response):
        return entry
    chosen = variant(quality, entry.size)
    bounds = None if chosen is None else segment_bounds(chosen.size, settings.segment_bytes, index)
    if chosen is None or bounds is None:
        return PlainTextResponse("not found", status_code=404)
    offset, length = bounds
    video_id = entry.video_id
    return StreamingResponse(
        iter_content(settings.seed, video_id, chosen.size, offset, length, salt=chosen.salt),
        media_type=SEGMENT_MIME,
        headers={"Content-Length": str(length)},
    )
