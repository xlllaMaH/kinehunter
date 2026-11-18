"""Публичные ручки мока: страница видео, HLS (манифест, плейлисты, сегменты), проверка живости."""

from typing import Annotated

from fastapi import APIRouter, Depends, Request
from fastapi.responses import (
    HTMLResponse,
    PlainTextResponse,
    RedirectResponse,
    Response,
    StreamingResponse,
)

from mock.api.pages import render_page
from mock.config import Settings, get_settings
from mock.domain.byte_range import UNSATISFIABLE, parse_byte_range
from mock.domain.catalog import Entry, Outcome, resolve
from mock.domain.clips import poster_for
from mock.domain.content import iter_content
from mock.domain.hls import (
    PLAYLIST_MIME,
    SEGMENT_MIME,
    master_playlist,
    media_playlist,
    segment_bounds,
    variant,
)
from mock.domain.ids import MAX_VIDEO_ID, SLUG_PATTERN, id_from_slug, id_from_uuid, slug_for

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
    """Ответ, если потока нет: как у страницы, плюс 404 для видео без ссылки на скачивание."""
    if entry.outcome is Outcome.NO_DOWNLOAD:
        return PlainTextResponse("not found", status_code=404)
    return _error_response(entry)


@router.get("/_health")
async def health() -> dict[str, str]:
    return {"status": "ok"}


@router.get("/{video_id:int}")
async def video_page_by_id(video_id: int, settings: SettingsDep) -> Response:
    """Как у Kinescope: числовой адрес перенаправляет на короткий (308), а не отдаёт страницу."""
    if video_id > MAX_VIDEO_ID:  # такого id быть не может, короткий адрес для него не построить
        return PlainTextResponse("not found", status_code=404)
    entry = resolve(video_id, settings)
    # FOUND и NO_DOWNLOAD: страница есть
    return _error_response(entry) or RedirectResponse(
        f"/{slug_for(settings.seed, video_id)}", status_code=308
    )


@router.get("/{slug}")
async def video_page(slug: str, request: Request, settings: SettingsDep) -> Response:
    video_id = id_from_slug(settings.seed, slug) if SLUG_PATTERN.fullmatch(slug) else None
    if video_id is None:
        return PlainTextResponse("not found", status_code=404)
    entry = resolve(video_id, settings)
    return _error_response(entry) or HTMLResponse(
        render_page(entry, str(request.base_url), settings.seed)
    )


def _entry_by_key(key: str, settings: Settings) -> Entry | None:
    """Видео по числовому id или по uuid из адреса манифеста; None, если ключ не наш."""
    if key.isascii() and key.isdigit():
        video_id = int(key)
        return resolve(video_id, settings) if video_id <= MAX_VIDEO_ID else None
    video_id = id_from_uuid(settings.seed, key)
    return None if video_id is None else resolve(video_id, settings)


def _hls_entry(key: str, settings: Settings) -> Entry | Response:
    """Видео с HLS-потоком или готовый ответ с ошибкой (как у страницы, плюс 404 без файла)."""
    entry = _entry_by_key(key, settings)
    if entry is None:
        return PlainTextResponse("not found", status_code=404)
    return _file_error_response(entry) or entry


@router.get("/posters/{key}/poster.jpg")
async def poster(key: str, settings: SettingsDep) -> Response:
    """Постер видео, как у настоящего сайта (`twitter:image` страницы). Есть у каждой страницы,
    которая существует (в том числе без ссылки на скачивание); у остальных ответ как у страницы."""
    entry = _entry_by_key(key, settings)
    if entry is None:
        return PlainTextResponse("not found", status_code=404)
    if entry.outcome not in (Outcome.FOUND, Outcome.NO_DOWNLOAD):
        return _error_response(entry) or PlainTextResponse("not found", status_code=404)
    image = poster_for(entry.video_id, entry.clip)
    if image is None:
        return PlainTextResponse("not found", status_code=404)
    return Response(
        image, media_type="image/jpeg", headers={"Cache-Control": "public, max-age=3600"}
    )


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
    chosen = variant(quality, entry.size, real_clip=entry.clip is not None)
    if chosen is None:
        return PlainTextResponse("not found", status_code=404)
    text = media_playlist(quality, chosen.size, settings.segment_bytes, settings.segment_seconds)
    return PlainTextResponse(text, media_type=PLAYLIST_MIME)


@router.get("/{key}/seg/{quality}/{index}.ts")
async def segment(
    key: str, quality: int, index: int, request: Request, settings: SettingsDep
) -> Response:
    entry = _hls_entry(key, settings)
    if isinstance(entry, Response):
        return entry
    chosen = variant(quality, entry.size, real_clip=entry.clip is not None)
    bounds = None if chosen is None else segment_bounds(chosen.size, settings.segment_bytes, index)
    if chosen is None or bounds is None:
        return PlainTextResponse("not found", status_code=404)
    offset, length = bounds
    headers = {"Content-Length": str(length), "Accept-Ranges": "bytes"}
    status = 200
    wanted = request.headers.get("range")
    span = parse_byte_range(wanted, length) if wanted else None
    if span is UNSATISFIABLE:
        return Response(status_code=416, headers={"Content-Range": f"bytes */{length}"})
    if span is not None:
        first, last = span  # type: ignore[misc]
        offset, status = offset + first, 206
        headers["Content-Length"] = str(last - first + 1)
        headers["Content-Range"] = f"bytes {first}-{last}/{length}"
        length = last - first + 1
    return StreamingResponse(
        iter_content(
            settings.seed,
            entry.video_id,
            chosen.size,
            offset,
            length,
            salt=chosen.salt,
            clip=entry.clip,
        ),
        status_code=status,
        media_type=SEGMENT_MIME,
        headers=headers,
    )
