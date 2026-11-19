"""API страницы «Загрузки» (этап 11): поиск скачанных видео и ссылка на просмотр.

Видео лежит в S3-хранилище (его туда заливает агент), координатор поток не проксирует: он проверяет
права и выдаёт временную presigned-ссылку, по которой браузер берёт файл с перемоткой (Range) через
nginx (`/s3/`). Смотреть может любая роль (viewer и выше); выдача ссылки пишется в аудит.
"""

from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Query, Request, status
from shared.s3 import presign_get

from coordinator.api.deps import RequireOperator, RequireViewer, SessionDep
from coordinator.api.errors import ApiError
from coordinator.api.schemas import MediaOut, MediaPage, MediaPlayOut, StorageOut
from coordinator.config import Settings
from coordinator.db.repo import media as media_repo
from coordinator.services import storage

router = APIRouter(prefix="/api/media", tags=["media"])

# Адрес хранилища для браузера: nginx на этом префиксе отрезает его и ставит Host Garage
PUBLIC_PREFIX = "/s3"
VIDEO_MIME = "video/mp4"


# Ссылки на превью подписываются «округлённым вниз» временем: в пределах окна они одинаковы и
# браузер берёт картинку из кэша, а не грузит её заново при каждом обновлении списка
THUMB_WINDOW_S = 1800
THUMB_TTL_S = 3 * 3600  # даже в конце окна ссылка живёт ещё больше двух часов


def thumbnail_url(settings: Settings, key: str | None, now: datetime | None = None) -> str | None:
    cfg = settings.s3
    if cfg is None or key is None:
        return None
    moment = (now or datetime.now(UTC)).timestamp()
    window = datetime.fromtimestamp(moment - moment % THUMB_WINDOW_S, UTC)
    return PUBLIC_PREFIX + presign_get(cfg, key, expires=THUMB_TTL_S, now=window)


def _out(row: media_repo.MediaRow, settings: Settings) -> MediaOut:
    return MediaOut(
        external_id=row.external_id,
        title=row.title,
        size=row.size,
        sha256=row.sha256,
        available=row.available,
        worker=row.worker_name,
        thumbnail_url=thumbnail_url(settings, row.thumb_key if row.available else None),
        downloaded_at=row.downloaded_at,
        uploaded_at=row.uploaded_at,
    )


@router.get("", dependencies=[RequireViewer], response_model=MediaPage)
async def list_media(
    request: Request,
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
    settings: Settings = request.app.state.settings
    return MediaPage(
        items=[_out(r, settings) for r in rows], total=total, limit=limit, offset=offset
    )


@router.get("/storage", dependencies=[RequireViewer], response_model=StorageOut)
async def storage_usage(request: Request, session: SessionDep) -> StorageOut:
    """Сколько места занимают видео в хранилище и какой у него потолок (любая роль)."""
    videos, used = await media_repo.storage_usage(session)
    settings: Settings = request.app.state.settings
    limit = settings.s3_bucket_max_gb
    return StorageOut(
        used_bytes=used,
        total_bytes=None if limit is None else limit * 1024**3,
        videos=videos,
    )


@router.get("/{external_id}", dependencies=[RequireViewer], response_model=MediaOut)
async def get_media(external_id: int, request: Request, session: SessionDep) -> MediaOut:
    row = await media_repo.get(session, external_id)
    if row is None:
        raise ApiError(404, "media_not_found", f"video {external_id} was not downloaded")
    return _out(row, request.app.state.settings)


@router.delete(
    "/{external_id}", dependencies=[RequireOperator], status_code=status.HTTP_204_NO_CONTENT
)
async def delete_media(external_id: int, request: Request, session: SessionDep) -> None:
    """Удаляет видео насовсем: объекты в хранилище (видео, метаданные, превью), запись каталога и
    записи файлов. Необратимо. Если хранилище не отвечает, ничего не удаляется (502), повторить
    можно позже. Видео, лежащее только на агенте, удалять нечего (404): оно не в каталоге."""
    settings: Settings = request.app.state.settings
    cfg = settings.s3_admin
    if cfg is None:
        raise ApiError(503, "storage_disabled", "the video storage is not configured for deletion")
    row = await media_repo.get_stored(session, external_id)
    if row is None:
        raise ApiError(404, "media_not_found", f"video {external_id} is not in the storage")
    try:
        await storage.delete_objects(
            cfg, storage.video_keys(external_id, row.s3_key, row.thumb_key)
        )
    except storage.StorageError as exc:
        raise ApiError(502, "storage_error", str(exc)) from exc
    await media_repo.forget(session, [external_id])
    await media_repo.forget_files(session, [external_id])
    # Фиксируем до ответа: иначе клиент, обновив список, мог бы ещё увидеть удалённое видео
    await session.commit()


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
