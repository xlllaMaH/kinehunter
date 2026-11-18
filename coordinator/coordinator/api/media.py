"""API страницы «Загрузки» (этап 11): поиск скачанных видео и ссылка на просмотр.

Видео лежит в S3-хранилище (его туда заливает агент), координатор поток не проксирует: он проверяет
права и выдаёт временную presigned-ссылку, по которой браузер берёт файл с перемоткой (Range) через
nginx (`/s3/`). Смотреть может любая роль (viewer и выше); выдача ссылки пишется в аудит.
"""

from typing import Annotated

from fastapi import APIRouter, Query, Request
from shared.s3 import presign_get

from coordinator.api.deps import RequireViewer, SessionDep
from coordinator.api.errors import ApiError
from coordinator.api.schemas import MediaOut, MediaPage, MediaPlayOut
from coordinator.config import Settings
from coordinator.db.repo import media as media_repo

router = APIRouter(prefix="/api/media", tags=["media"])

# Адрес хранилища для браузера: nginx на этом префиксе отрезает его и ставит Host Garage
PUBLIC_PREFIX = "/s3"
VIDEO_MIME = "video/mp4"


def _out(row: media_repo.MediaRow) -> MediaOut:
    return MediaOut(
        external_id=row.external_id,
        title=row.title,
        size=row.size,
        sha256=row.sha256,
        available=row.available,
        worker=row.worker_name,
        downloaded_at=row.downloaded_at,
        uploaded_at=row.uploaded_at,
    )


@router.get("", dependencies=[RequireViewer], response_model=MediaPage)
async def list_media(
    session: SessionDep,
    q: Annotated[str | None, Query(max_length=200, description="название или id")] = None,
    available: Annotated[bool, Query(description="только доступные для просмотра")] = True,
    limit: Annotated[int, Query(ge=1, le=100)] = 24,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> MediaPage:
    """Скачанные видео: поиск по части названия (без учёта регистра) или по точному id."""
    rows, total = await media_repo.search(
        session, query=q, available_only=available, limit=limit, offset=offset
    )
    return MediaPage(items=[_out(r) for r in rows], total=total, limit=limit, offset=offset)


@router.get("/{external_id}", dependencies=[RequireViewer], response_model=MediaOut)
async def get_media(external_id: int, session: SessionDep) -> MediaOut:
    row = await media_repo.get(session, external_id)
    if row is None:
        raise ApiError(404, "media_not_found", f"video {external_id} was not downloaded")
    return _out(row)


@router.get("/{external_id}/play", dependencies=[RequireViewer], response_model=MediaPlayOut)
async def play_media(external_id: int, request: Request, session: SessionDep) -> MediaPlayOut:
    """Временная ссылка на видео (час по умолчанию). Запрос пишется в аудит (`media.play`)."""
    settings: Settings = request.app.state.settings
    cfg = settings.s3
    if cfg is None:
        raise ApiError(503, "storage_disabled", "the video storage is not configured")
    row = await media_repo.get(session, external_id)
    if row is None:
        raise ApiError(404, "media_not_found", f"video {external_id} was not downloaded")
    if not row.available or row.s3_key is None:
        raise ApiError(
            409, "not_uploaded", "the video is not in the storage yet: only the agent has the file"
        )
    ttl = settings.s3_presign_ttl_s
    url = PUBLIC_PREFIX + presign_get(cfg, row.s3_key, expires=ttl)
    return MediaPlayOut(url=url, mime=VIDEO_MIME, expires_in=ttl)
