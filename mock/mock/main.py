from typing import Annotated

from fastapi import Depends, FastAPI, Header, Request
from fastapi.responses import HTMLResponse, PlainTextResponse, Response, StreamingResponse

from mock import admin
from mock.catalog import Entry, Outcome, resolve
from mock.config import Settings, get_settings
from mock.content import expected_sha256, iter_content
from mock.pages import MIME_TYPE, render_page
from mock.ranges import RangeNotSatisfiableError, parse_range
from mock.stats import StatsMiddleware

app = FastAPI(title="mock-kinescope")
app.add_middleware(StatsMiddleware)
app.include_router(admin.router)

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


@app.get("/_health")
async def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/{video_id:int}")
async def video_page(video_id: int, request: Request, settings: SettingsDep) -> Response:
    entry = resolve(video_id, settings)
    # FOUND и NO_DOWNLOAD: страница есть
    return _error_response(entry) or HTMLResponse(render_page(entry, str(request.base_url)))


@app.get("/media/{video_id:int}/video.mp4")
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


@app.head("/media/{video_id:int}/video.mp4")
async def video_file_head(video_id: int, settings: SettingsDep) -> Response:
    entry = resolve(video_id, settings)
    if (error := _file_error_response(entry)) is not None:
        return error
    headers = _file_headers(settings, entry) | {
        "Content-Length": str(entry.size),
        "Content-Type": MIME_TYPE,
    }
    return Response(status_code=200, headers=headers)
