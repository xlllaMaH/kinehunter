"""API агента: регистрация и (дальше) heartbeat, lease, progress и остальное."""

from typing import Annotated

from fastapi import APIRouter, Header, Request
from shared.config import clamp_rps
from shared.protocol import (
    ChunkLease,
    Command,
    CompleteRequest,
    DownloadClaimRequest,
    DownloadClaimResponse,
    DownloadDoneRequest,
    FailRequest,
    HeartbeatRequest,
    HeartbeatResponse,
    LeaseRequest,
    LeaseResponse,
    OkResponse,
    ProgressRequest,
    ProgressResponse,
    QueuedDownload,
    QueuedDownloadsRequest,
    QueuedDownloadsResponse,
    RegisterRequest,
    RegisterResponse,
    UploadDoneRequest,
)
from shared.statuses import WorkerStatus
from sqlalchemy.ext.asyncio import AsyncSession

from coordinator.api.deps import CurrentWorker, SessionDep
from coordinator.api.errors import ApiError
from coordinator.api.idempotency import IdempotentRoute
from coordinator.config import Settings
from coordinator.db.models import Worker
from coordinator.db.repo import chunks, downloads, events, items, workers
from coordinator.db.repo.chunks import CloseOutcome
from coordinator.db.repo.downloads import ClaimOutcome, DoneOutcome
from coordinator.domain.enums import EventLevel, OperationResult
from coordinator.domain.rps import split_rps
from coordinator.security import issue_token, secrets_match, token_matches
from coordinator.services import jobs as jobs_service
from coordinator.services import live

router = APIRouter(prefix="/api/workers", tags=["workers"])
# Все POST агента после регистрации: повтор с тем же idempotency_key даёт тот же ответ
agent_router = APIRouter(prefix="/api/workers", tags=["workers"], route_class=IdempotentRoute)


def _check_enrollment_key(settings: Settings, supplied: str | None) -> None:
    expected = settings.agent_enrollment_key
    if expected is None:
        raise ApiError(503, "enrollment_disabled", "agent registration is not configured")
    if supplied is None or not secrets_match(supplied, expected.get_secret_value()):
        raise ApiError(401, "bad_enrollment_key", "invalid enrollment key")


@router.post("/register", response_model=RegisterResponse)
async def register(
    body: RegisterRequest,
    request: Request,
    enrollment_key: Annotated[str | None, Header(alias="X-Enrollment-Key")] = None,
) -> RegisterResponse:
    """Находит или создаёт агента по имени и выдаёт новый токен.

    Повторная регистрация того же агента выдаёт новый токен, а старый перестаёт работать.
    Запись коммитится до ответа (своя транзакция, а не общая на запрос): общая закрывается уже
    после отправки ответа, и агент успевал прийти с новым токеном раньше коммита, получал 401,
    регистрировался снова и отзывал только что выданный токен. Под нагрузкой цикл не кончался.
    """
    settings: Settings = request.app.state.settings
    _check_enrollment_key(settings, enrollment_key)
    async with request.app.state.session_factory() as session, session.begin():
        registration = await workers.register(
            session, name=body.name, threads=body.threads, version=body.version
        )
        worker_id = registration.worker.id
        token, token_hash = issue_token(worker_id)
        await workers.set_token_hash(session, worker_id, token_hash)
    return RegisterResponse(
        worker_id=worker_id, token=token, heartbeat_interval_s=settings.heartbeat_interval_s
    )


async def _rotation_step(
    request: Request, session: AsyncSession, worker: Worker, authorization: str | None
) -> str | None:
    """Ротация токена: новый токен отдаётся, пока агент подписывается прежним, и забывается,
    когда агент перешёл на новый."""
    if worker.prev_token_hash is None:
        return None
    redis = request.app.state.redis
    scheme, _, supplied = (authorization or "").partition(" ")
    on_new_token = scheme.lower() == "bearer" and token_matches(supplied.strip(), worker.token_hash)
    if on_new_token:
        await workers.finish_rotation(session, worker.id)
        await live.drop_new_token(redis, worker.id)
        return None
    return await live.pending_new_token(redis, worker.id)


@agent_router.post("/{worker_id}/heartbeat", response_model=HeartbeatResponse)
async def heartbeat(
    body: HeartbeatRequest,
    request: Request,
    session: SessionDep,
    worker: CurrentWorker,
    authorization: Annotated[str | None, Header()] = None,
) -> HeartbeatResponse:
    """Отмечает, что агент жив, продлевает его аренды и сообщает ему лимиты и команды.

    Что делает координатор: `last_heartbeat` и статус в Postgres, снимок в Redis с TTL (потеря
    Redis heartbeat не ломает), продление аренд всех блоков агента. В ответ: число потоков, свой
    кусок общего лимита запросов и команды. CANCEL приходит, если агент держит блок задания,
    которое останавливают; PAUSE, если оператор отключил самого агента. Мягкая пауза задания
    команды не требует: новых блоков агент просто не получает (lease отвечает «подожди»).
    """
    settings: Settings = request.app.state.settings
    status = await workers.touch_heartbeat(
        session, worker.id, disk_free=body.resources.disk_free if body.resources else None
    )
    extended = await chunks.extend_all(
        session, worker_id=worker.id, lease_seconds=settings.lease_seconds
    )
    # что агент качает сейчас: пока он об этом сообщает, reaper не считает загрузку потерянной
    await downloads.touch_active(
        session, worker_id=worker.id, reported=[(d.item_id, d.bytes_done) for d in body.downloads]
    )

    commands: list[Command] = []
    if status is WorkerStatus.DISABLED:
        commands.append(Command.PAUSE)
    if await chunks.has_blocks_to_cancel(session, worker.id):
        commands.append(Command.CANCEL)

    await live.save_worker_snapshot(
        request.app.state.redis,
        worker.id,
        {
            "name": worker.name,
            "status": status.value if status else None,
            "resources": body.resources.model_dump(mode="json") if body.resources else None,
            "downloads": [d.model_dump(mode="json") for d in body.downloads],
            "leased_chunks": extended,
        },
        ttl_s=settings.worker_state_ttl_s,
    )

    # Общий RPS делится между агентами online по потокам. Сам агент в расчёте всегда есть: даже
    # отключённый оператором (disabled) получает свою долю от того, что осталось бы с ним.
    sharing = await workers.online_threads(session)
    sharing[worker.id] = worker.threads
    new_token = await _rotation_step(request, session, worker, authorization)
    threads, job_rps_cap = await jobs_service.worker_settings(session, worker)
    total_rps = settings.total_rps if job_rps_cap is None else min(settings.total_rps, job_rps_cap)
    quota = split_rps(total_rps, sharing)[worker.id]
    return HeartbeatResponse(
        rps_quota=clamp_rps(quota),
        threads=threads,
        commands=commands,
        new_token=new_token,
    )


@agent_router.post("/{worker_id}/lease", response_model=LeaseResponse)
async def lease(
    body: LeaseRequest, request: Request, session: SessionDep, worker: CurrentWorker
) -> LeaseResponse:
    """Выдаёт агенту блок в аренду или просит подождать, если выдавать нечего.

    Агент, который уже держит блок (перезапустился или повторил запрос), получает тот же блок.
    Отключённый агент, пауза и остановка задания, пустая очередь: всё это «подожди N секунд».
    """
    settings: Settings = request.app.state.settings
    chunk = await chunks.lease(
        session,
        worker_id=worker.id,
        lease_seconds=settings.lease_seconds,
        min_free_bytes=settings.min_free_bytes,
    )
    if chunk is None or chunk.lease_expires_at is None:
        return LeaseResponse(wait_s=settings.lease_idle_wait_s)
    return LeaseResponse(
        chunk=ChunkLease(
            chunk_id=chunk.id,
            start=chunk.start,
            end=chunk.end,
            next_id=chunk.next_id,
            lease_until=chunk.lease_expires_at,
        )
    )


@agent_router.post("/{worker_id}/progress", response_model=ProgressResponse)
async def progress(
    body: ProgressRequest, request: Request, session: SessionDep, worker: CurrentWorker
) -> ProgressResponse:
    """Принимает пачку результатов проверки и позицию `next_id` по блоку агента.

    Блок должен по-прежнему принадлежать агенту, иначе 409: его отдали другому или он уже
    закрыт, и результаты этого агента не записываются. Аренда продлевается вместе с прогрессом.
    Результаты за пределами блока и `next_id` вне блока отклоняются целиком (422), ничего не
    сохраняется. Повтор той же пачки безвреден: `next_id` не двигается назад, а статусы не
    откатываются.
    """
    settings: Settings = request.app.state.settings
    try:
        chunk = await chunks.renew(
            session,
            chunk_id=body.chunk_id,
            worker_id=worker.id,
            next_id=body.next_id,
            lease_seconds=settings.lease_seconds,
        )
    except chunks.NextIdOutOfRangeError as exc:
        raise ApiError(422, "next_id_out_of_range", str(exc)) from exc
    if chunk is None:
        raise ApiError(409, "chunk_not_owned", "the chunk is no longer leased to this worker")

    outside = [r.external_id for r in body.results if not chunk.start <= r.external_id <= chunk.end]
    if outside:
        raise ApiError(
            422,
            "result_outside_chunk",
            f"result id {outside[0]} is outside of the chunk [{chunk.start},{chunk.end}]",
        )
    await items.upsert_many(session, chunk.job_id, body.results)
    item_ids = await items.found_item_ids(session, chunk.job_id, body.results)
    # Коммит до ответа: общая транзакция запроса закрывается уже после отправки ответа, и агент
    # успевал прийти с claim по этим item_ids раньше коммита и получал 404 unknown_item (скачивание
    # шло рывками: брошенное подбирал только pickup раз в 15 с)
    lease_until = chunk.lease_expires_at
    await session.commit()
    return ProgressResponse(lease_until=lease_until, item_ids=item_ids)


@agent_router.post("/{worker_id}/complete", response_model=OkResponse)
async def complete(body: CompleteRequest, session: SessionDep, worker: CurrentWorker) -> OkResponse:
    """Закрывает блок как выполненный: только владельцу и только если пройден весь блок."""
    closed = await chunks.complete(session, chunk_id=body.chunk_id, worker_id=worker.id)
    match closed.outcome:
        case CloseOutcome.DONE:
            assert closed.chunk is not None
            await events.record(
                session,
                operation="chunk.complete",
                result=OperationResult.SUCCESS,
                job_id=closed.chunk.job_id,
                worker_id=worker.id,
                chunk_id=closed.chunk.id,
                details={"start": closed.chunk.start, "end": closed.chunk.end},
            )
        case CloseOutcome.ALREADY_DONE:
            pass  # повтор запроса: уже закрыт этим агентом
        case CloseOutcome.INCOMPLETE:
            assert closed.chunk is not None
            raise ApiError(
                409,
                "chunk_incomplete",
                f"next_id is {closed.chunk.next_id}, the chunk ends at {closed.chunk.end}: "
                "send the missing progress before complete",
            )
        case _:
            raise ApiError(409, "chunk_not_owned", "the chunk is no longer leased to this worker")
    return OkResponse()


@agent_router.post("/{worker_id}/fail", response_model=OkResponse)
async def fail(
    body: FailRequest, request: Request, session: SessionDep, worker: CurrentWorker
) -> OkResponse:
    """Агент не смог обработать блок: блок вернётся в очередь или станет failed, если попытки
    кончились. Причина попадает в журнал событий."""
    settings: Settings = request.app.state.settings
    closed = await chunks.fail(
        session,
        chunk_id=body.chunk_id,
        worker_id=worker.id,
        max_attempts=settings.chunk_max_attempts,
        cancelled=body.cancelled,
    )
    if closed.outcome is CloseOutcome.NOT_OWNER or closed.chunk is None:
        raise ApiError(409, "chunk_not_owned", "the chunk is no longer leased to this worker")
    exhausted = closed.outcome is CloseOutcome.FAILED
    await events.record(
        session,
        operation="chunk.cancelled" if body.cancelled else "chunk.fail",
        result=OperationResult.SUCCESS if body.cancelled else OperationResult.FAILURE,
        level=EventLevel.INFO
        if body.cancelled
        else (EventLevel.ERROR if exhausted else EventLevel.WARNING),
        job_id=closed.chunk.job_id,
        worker_id=worker.id,
        chunk_id=closed.chunk.id,
        error_code="chunk_failed",
        message=body.reason,
        details={"outcome": closed.outcome.value, "attempt": closed.chunk.attempt},
    )
    return OkResponse()


@agent_router.post("/{worker_id}/downloads/queued", response_model=QueuedDownloadsResponse)
async def queued_downloads(
    body: QueuedDownloadsRequest, request: Request, session: SessionDep, worker: CurrentWorker
) -> QueuedDownloadsResponse:
    """Что скачать агенту без дела: видео, оставшиеся без хозяина (5.16a).

    Это элементы, чью загрузку потерял reaper, и найденные, но давно не тронутые. Агент ставит их
    в свою очередь и идёт обычным путём (claim, скачивание, done). Агенту, у которого мало места
    или которого отключили, ничего не выдаётся. Один элемент могут получить двое, лишнего
    скачивания это не даст: `claim` пропустит только одного.
    """
    settings: Settings = request.app.state.settings
    low_disk = worker.disk_free is not None and worker.disk_free < settings.min_free_bytes
    if worker.status is WorkerStatus.DISABLED or low_disk:
        return QueuedDownloadsResponse()
    found = await downloads.orphans(
        session,
        worker_id=worker.id,
        limit=body.limit,
        found_older_than_s=settings.orphan_found_after_s,
    )
    return QueuedDownloadsResponse(
        items=[
            QueuedDownload(
                item_id=o.item_id,
                external_id=o.external_id,
                manifest_url=o.manifest_url,
                title=o.title,
                poster_url=o.poster_url,
            )
            for o in found
        ]
    )


@agent_router.post("/{worker_id}/downloads/claim", response_model=DownloadClaimResponse)
async def claim_download(
    body: DownloadClaimRequest, session: SessionDep, worker: CurrentWorker
) -> DownloadClaimResponse:
    """Разрешение скачать файл элемента. `granted=false`, если файл уже качает другой агент
    или уже скачан: агенту его качать не нужно. Элемент без файла это 409, неизвестный 404."""
    result = await downloads.claim(session, item_id=body.item_id, worker_id=worker.id)
    match result.outcome:
        case ClaimOutcome.GRANTED:
            # Коммит до ответа: мелкий файл агент скачивает быстрее, чем закроется общая транзакция
            # запроса, и его downloads/done не находил загрузку (404 unknown_download)
            await session.commit()
            return DownloadClaimResponse(granted=True, download_id=result.download_id)
        case ClaimOutcome.BUSY | ClaimOutcome.ALREADY_COMPLETED:
            return DownloadClaimResponse(granted=False)
        case ClaimOutcome.UNKNOWN_ITEM:
            raise ApiError(404, "unknown_item", "no such item")
        case _:
            raise ApiError(409, "not_downloadable", "the item has no file to download")


@agent_router.post("/{worker_id}/uploads/done", response_model=OkResponse)
async def finish_upload(
    body: UploadDoneRequest, session: SessionDep, worker: CurrentWorker
) -> OkResponse:
    """Агент залил видео в S3: файлы с этим id и sha256 становятся доступны для просмотра."""
    marked = await downloads.mark_uploaded(
        session,
        external_id=body.external_id,
        size=body.size,
        sha256=body.sha256,
        key=body.key,
        thumb_key=body.thumb_key,
    )
    if marked == 0:
        raise ApiError(404, "unknown_file", "no such file in the database")
    await events.record(
        session,
        operation="upload.done",
        result=OperationResult.SUCCESS,
        external_id=body.external_id,
        worker_id=worker.id,
        details={"key": body.key, "size": body.size, "sha256": body.sha256, "files": marked},
    )
    return OkResponse()


@agent_router.post("/{worker_id}/downloads/done", response_model=OkResponse)
async def finish_download(
    body: DownloadDoneRequest, session: SessionDep, worker: CurrentWorker
) -> OkResponse:
    """Записывает проверенный файл (путь, размер, sha256) и завершает загрузку агента."""
    outcome = await downloads.done(
        session,
        download_id=body.download_id,
        worker_id=worker.id,
        path=body.path,
        size=body.size,
        sha256=body.sha256,
    )
    match outcome:
        case DoneOutcome.COMPLETED:
            context = await downloads.item_context(session, body.download_id)
            await events.record(
                session,
                operation="download.done",
                result=OperationResult.SUCCESS,
                job_id=context[0] if context else None,
                external_id=context[1] if context else None,
                worker_id=worker.id,
                details={"path": body.path, "size": body.size, "sha256": body.sha256},
            )
        case DoneOutcome.ALREADY_COMPLETED:
            pass  # повтор запроса: тот же файл уже записан
        case DoneOutcome.NOT_FOUND:
            raise ApiError(404, "unknown_download", "no such download")
        case DoneOutcome.NOT_OWNER:
            raise ApiError(409, "download_not_owned", "the download belongs to another worker")
        case DoneOutcome.NOT_ACTIVE:
            raise ApiError(409, "download_not_active", "the download was already marked failed")
        case DoneOutcome.CONFLICT:
            raise ApiError(409, "download_conflict", "the download is complete with another file")
    # Коммит до ответа: общая транзакция запроса закрывается после отправки ответа, а агент сразу
    # заливает файл в S3 и шлёт uploads/done, который не находил файл (404 unknown_file)
    await session.commit()
    return OkResponse()
