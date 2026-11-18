"""Таблицы координатора (SQLAlchemy 2.0, стиль Mapped). Время везде timestamptz, то есть UTC."""

from datetime import datetime
from enum import StrEnum
from typing import Any

from shared.statuses import ChunkStatus, DownloadStatus, ItemStatus, JobStatus, WorkerStatus
from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    Enum,
    ForeignKey,
    Identity,
    Index,
    Integer,
    MetaData,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    and_,
    column,
    func,
    or_,
    text,
)
from sqlalchemy.dialects.postgresql import INET, JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from coordinator.domain.enums import (
    EventLevel,
    OperationResult,
    RoleName,
    ServerAuthType,
    ServerStatus,
)

# Единые имена ограничений и индексов: Alembic не придумывает их сам, миграции предсказуемы.
NAMING_CONVENTION = {
    "ix": "ix_%(column_0_label)s",
    "uq": "uq_%(table_name)s_%(column_0_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


class Base(DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING_CONVENTION)


class Model(Base):
    """Общие поля всех таблиц: id, created_at, updated_at."""

    __abstract__ = True

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


def status_enum(enum: type[StrEnum], name: str) -> Enum:
    """Статус как VARCHAR(32) + CHECK по значениям enum (не нативный ENUM Postgres).

    Новый статус добавляется обычной миграцией; в БД лежат значения ("created"), не имена.
    """
    return Enum(
        enum,
        name=name,
        native_enum=False,
        create_constraint=True,
        length=32,
        values_callable=lambda e: [member.value for member in e],
    )


class Job(Model):
    __tablename__ = "jobs"
    __table_args__ = (
        CheckConstraint("range_start >= 0", name="range_start_nonnegative"),
        CheckConstraint("range_end IS NULL OR range_end >= range_start", name="range_order"),
        CheckConstraint("chunk_size > 0", name="chunk_size_positive"),
        Index("ix_jobs_status", "status"),
    )

    name: Mapped[str] = mapped_column(String(200))
    # Границы диапазона включительно; range_end NULL означает бесконечный диапазон.
    range_start: Mapped[int] = mapped_column(BigInteger)
    range_end: Mapped[int | None] = mapped_column(BigInteger)
    status: Mapped[JobStatus] = mapped_column(
        status_enum(JobStatus, "job_status"),
        default=JobStatus.CREATED,
        server_default=JobStatus.CREATED.value,
    )
    chunk_size: Mapped[int] = mapped_column(Integer, default=1000, server_default=text("1000"))
    # Лимиты и стоп-условия (RPS, потоки, время...); схему проверяет Pydantic в сервисе заданий.
    limits: Mapped[dict[str, Any]] = mapped_column(
        JSONB, default=dict, server_default=text("'{}'::jsonb")
    )
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class JobWorker(Model):
    """Агент, подключённый к заданию, и его число потоков именно для этого задания."""

    __tablename__ = "job_workers"
    __table_args__ = (
        UniqueConstraint("job_id", "worker_id", name="uq_job_workers_job_id_worker_id"),
        CheckConstraint("threads IS NULL OR threads > 0", name="threads_positive"),
        Index("ix_job_workers_worker_id", "worker_id"),
    )

    job_id: Mapped[int] = mapped_column(ForeignKey("jobs.id", ondelete="CASCADE"))
    # Внешние ключи заданы именами таблиц, порядок определения моделей не важен.
    worker_id: Mapped[int] = mapped_column(ForeignKey("workers.id", ondelete="CASCADE"))
    threads: Mapped[int | None] = mapped_column(Integer)


class RangeChunk(Model):
    """Блок диапазона id, который выдаётся агентам в аренду.

    Границы start и end включительно; next_id — первый ещё не обработанный id
    (после последнего id равен end + 1).
    """

    __tablename__ = "range_chunks"
    __table_args__ = (
        # end — зарезервированное слово SQL: выражения через column(), чтобы имя квотировалось
        CheckConstraint(column("start") >= 0, name="start_nonnegative"),
        CheckConstraint(column("start") <= column("end"), name="range_order"),
        CheckConstraint(
            and_(column("next_id") >= column("start"), column("next_id") <= column("end") + 1),
            name="next_id_in_range",
        ),
        CheckConstraint(column("attempt") >= 0, name="attempt_nonnegative"),
        # выданный блок обязан знать арендатора и срок аренды
        CheckConstraint(
            or_(
                column("status") != ChunkStatus.LEASED.value,
                and_(
                    column("leased_by").is_not(None),
                    column("lease_expires_at").is_not(None),
                ),
            ),
            name="lease_has_owner_and_deadline",
        ),
        UniqueConstraint("job_id", "start", "end", name="uq_range_chunks_job_id_start_end"),
        # (job_id, status, start): lease берёт свободные блоки задания сразу в порядке start,
        # не перебирая выполненные; запросы только по (job_id, status) тоже используют индекс
        Index("ix_range_chunks_job_id_status_start", "job_id", "status", "start"),
        # Выданных блоков всегда мало (не больше числа агентов), а индекс только по ним. Он
        # обслуживает heartbeat (аренды агента) и reaper (просроченные аренды перебираются
        # по этому же крошечному индексу, отдельный индекс по сроку только замедлял бы lease).
        Index(
            "ix_range_chunks_leased_by_active",
            "leased_by",
            postgresql_where=text("status = 'leased'"),
        ),
    )

    job_id: Mapped[int] = mapped_column(ForeignKey("jobs.id", ondelete="CASCADE"))
    start: Mapped[int] = mapped_column(BigInteger)
    end: Mapped[int] = mapped_column(BigInteger)
    next_id: Mapped[int] = mapped_column(BigInteger)
    status: Mapped[ChunkStatus] = mapped_column(
        status_enum(ChunkStatus, "chunk_status"),
        default=ChunkStatus.PENDING,
        server_default=ChunkStatus.PENDING.value,
    )
    # Удаление агента не должно удалять блоки: арендатор просто обнуляется.
    leased_by: Mapped[int | None] = mapped_column(ForeignKey("workers.id", ondelete="SET NULL"))
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    attempt: Mapped[int] = mapped_column(Integer, default=0, server_default=text("0"))


class Item(Model):
    """Результат проверки одного id внутри задания; на пару (job_id, external_id) одна строка."""

    __tablename__ = "items"
    __table_args__ = (
        CheckConstraint(column("attempts") >= 0, name="attempts_nonnegative"),
        CheckConstraint(
            or_(
                column("http_status").is_(None),
                and_(column("http_status") >= 100, column("http_status") <= 599),
            ),
            name="http_status_range",
        ),
        UniqueConstraint("job_id", "external_id", name="uq_items_job_id_external_id"),
        Index("ix_items_job_id_status", "job_id", "status"),
    )

    job_id: Mapped[int] = mapped_column(ForeignKey("jobs.id", ondelete="CASCADE"))
    external_id: Mapped[int] = mapped_column(BigInteger)
    status: Mapped[ItemStatus] = mapped_column(
        status_enum(ItemStatus, "item_status"),
        default=ItemStatus.PENDING,
        server_default=ItemStatus.PENDING.value,
    )
    http_status: Mapped[int | None] = mapped_column(SmallInteger)
    attempts: Mapped[int] = mapped_column(Integer, default=0, server_default=text("0"))
    error: Mapped[str | None] = mapped_column(Text)


class MediaMetadata(Model):
    """Что нашли на странице видео: одна запись на элемент."""

    __tablename__ = "media_metadata"
    __table_args__ = (CheckConstraint(column("size") >= 0, name="size_nonnegative"),)

    item_id: Mapped[int] = mapped_column(ForeignKey("items.id", ondelete="CASCADE"), unique=True)
    title: Mapped[str | None] = mapped_column(Text)
    page_url: Mapped[str] = mapped_column(Text)
    file_url: Mapped[str | None] = mapped_column(Text)  # у страницы без ссылки на скачивание NULL
    poster_url: Mapped[str | None] = mapped_column(Text)  # постер страницы (twitter:image), 11.16
    mime: Mapped[str | None] = mapped_column(String(100))
    size: Mapped[int | None] = mapped_column(BigInteger)


class Download(Model):
    """Попытка скачать файл элемента. Одновременно активна не больше одной на элемент."""

    __tablename__ = "downloads"
    __table_args__ = (
        CheckConstraint(column("bytes_done") >= 0, name="bytes_done_nonnegative"),
        # claim = INSERT ... ON CONFLICT DO NOTHING: второй агент не может начать ту же загрузку
        Index(
            "uq_downloads_item_id_active",
            "item_id",
            unique=True,
            postgresql_where=text("status = 'downloading'"),
        ),
        # история попыток элемента и быстрое каскадное удаление элементов. Загрузки пропавшего
        # агента (reaper) отдельного индекса не требуют: активных мало, и их перебирает
        # частичный уникальный индекс выше.
        Index("ix_downloads_item_id", "item_id"),
    )

    item_id: Mapped[int] = mapped_column(ForeignKey("items.id", ondelete="CASCADE"))
    worker_id: Mapped[int | None] = mapped_column(ForeignKey("workers.id", ondelete="SET NULL"))
    status: Mapped[DownloadStatus] = mapped_column(
        status_enum(DownloadStatus, "download_status"),
        default=DownloadStatus.DOWNLOADING,
        server_default=DownloadStatus.DOWNLOADING.value,
    )
    bytes_done: Mapped[int] = mapped_column(BigInteger, default=0, server_default=text("0"))


class File(Model):
    """Готовый проверенный файл. После заливки в S3 заполнены s3_key и uploaded_at (этап 11)."""

    __tablename__ = "files"
    __table_args__ = (
        CheckConstraint(column("size") >= 0, name="size_nonnegative"),
        CheckConstraint(text("sha256 ~ '^[0-9a-f]{64}$'"), name="sha256_is_lowercase_hex"),
        UniqueConstraint("download_id", "path", name="uq_files_download_id_path"),
        Index(
            "ix_files_uploaded_at", "uploaded_at", postgresql_where=text("uploaded_at IS NOT NULL")
        ),
    )

    download_id: Mapped[int] = mapped_column(ForeignKey("downloads.id", ondelete="CASCADE"))
    worker_id: Mapped[int | None] = mapped_column(ForeignKey("workers.id", ondelete="SET NULL"))
    path: Mapped[str] = mapped_column(Text)
    size: Mapped[int] = mapped_column(BigInteger)
    sha256: Mapped[str] = mapped_column(String(64))
    # Ключ видео в бакете S3 и время подтверждённой заливки; NULL: файл только на томе агента
    s3_key: Mapped[str | None] = mapped_column(Text)
    uploaded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Ключ превью (кадр JPEG) в том же бакете; NULL: превью нет
    thumb_key: Mapped[str | None] = mapped_column(Text)


class Media(Model):
    """Видео в хранилище (11.17): каталог «Загрузок», не зависит от заданий.

    Одна строка на видео (`external_id`). `job_id` и `worker_id` только подсказки, откуда оно
    взялось: при удалении задания или агента обнуляются, а видео остаётся и смотрится.
    """

    __tablename__ = "media"
    __table_args__ = (
        CheckConstraint(column("size") >= 0, name="size_nonnegative"),
        CheckConstraint(text("sha256 ~ '^[0-9a-f]{64}$'"), name="sha256_is_lowercase_hex"),
        UniqueConstraint("external_id", name="uq_media_external_id"),
        Index("ix_media_uploaded_at", "uploaded_at"),
        Index("ix_media_job_id", "job_id"),
    )

    external_id: Mapped[int] = mapped_column(BigInteger)
    title: Mapped[str | None] = mapped_column(Text)
    size: Mapped[int] = mapped_column(BigInteger)
    sha256: Mapped[str] = mapped_column(String(64))
    s3_key: Mapped[str] = mapped_column(Text)
    thumb_key: Mapped[str | None] = mapped_column(Text)
    uploaded_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    worker_id: Mapped[int | None] = mapped_column(ForeignKey("workers.id", ondelete="SET NULL"))
    job_id: Mapped[int | None] = mapped_column(ForeignKey("jobs.id", ondelete="SET NULL"))


class Worker(Model):
    """Агент. В базе только хеш токена, сам токен выдаётся один раз при регистрации."""

    __tablename__ = "workers"
    __table_args__ = (
        CheckConstraint(column("threads") > 0, name="threads_positive"),
        CheckConstraint(func.length(column("name")) > 0, name="name_not_empty"),
    )

    name: Mapped[str] = mapped_column(String(100), unique=True)
    version: Mapped[str | None] = mapped_column(String(50))
    # offline по умолчанию: засеянный из stand.yaml агент становится online после регистрации
    status: Mapped[WorkerStatus] = mapped_column(
        status_enum(WorkerStatus, "worker_status"),
        default=WorkerStatus.OFFLINE,
        server_default=WorkerStatus.OFFLINE.value,
    )
    last_heartbeat: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    threads: Mapped[int] = mapped_column(Integer)
    token_hash: Mapped[str | None] = mapped_column(String(255))
    # Ротация (6.14): прежний токен ещё действует до prev_token_expires_at, чтобы агент успел
    # получить новый в ответе на heartbeat
    prev_token_hash: Mapped[str | None] = mapped_column(String(255))
    prev_token_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Свободное место на диске агента по его последнему heartbeat; NULL: агент его не сообщал
    disk_free: Mapped[int | None] = mapped_column(BigInteger)


class WorkerMetric(Model):
    """Снимок ресурсов агента (раз в 30 с). Набор метрик задаёт агент, поэтому JSONB."""

    __tablename__ = "worker_metrics"
    __table_args__ = (Index("ix_worker_metrics_worker_id_ts", "worker_id", "ts"),)

    worker_id: Mapped[int] = mapped_column(ForeignKey("workers.id", ondelete="CASCADE"))
    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    metrics: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)


class User(Model):
    """Пользователь веб-интерфейса. В базе только argon2-хеш пароля."""

    __tablename__ = "users"
    __table_args__ = (
        CheckConstraint(
            column("username") == func.lower(column("username")), name="username_lowercase"
        ),
        CheckConstraint(func.length(column("username")) > 0, name="username_not_empty"),
    )

    username: Mapped[str] = mapped_column(String(100), unique=True)
    password_hash: Mapped[str] = mapped_column(String(255))
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, server_default=text("true"))
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Role(Model):
    """Справочник ролей; строки заводит seed (задача 2.18)."""

    __tablename__ = "roles"

    name: Mapped[RoleName] = mapped_column(status_enum(RoleName, "role_name"), unique=True)


class UserRole(Model):
    __tablename__ = "user_roles"
    __table_args__ = (
        UniqueConstraint("user_id", "role_id", name="uq_user_roles_user_id_role_id"),
        Index("ix_user_roles_role_id", "role_id"),  # у кого есть роль, каскад по ролям
    )

    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    role_id: Mapped[int] = mapped_column(ForeignKey("roles.id", ondelete="CASCADE"))


class Event(Model):
    """Системный журнал: что происходило с заданиями, блоками, агентами и id."""

    __tablename__ = "events"
    __table_args__ = (
        Index("ix_events_ts", "ts"),
        Index("ix_events_job_id_ts", "job_id", "ts"),
        # ON DELETE SET NULL: без этих индексов удаление блока или агента сканирует весь журнал
        Index("ix_events_chunk_id", "chunk_id", postgresql_where=text("chunk_id IS NOT NULL")),
        Index("ix_events_worker_id", "worker_id", postgresql_where=text("worker_id IS NOT NULL")),
    )

    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    level: Mapped[EventLevel] = mapped_column(
        status_enum(EventLevel, "event_level"),
        default=EventLevel.INFO,
        server_default=EventLevel.INFO.value,
    )
    # Журнал переживает удаление сущностей, поэтому SET NULL
    job_id: Mapped[int | None] = mapped_column(ForeignKey("jobs.id", ondelete="SET NULL"))
    worker_id: Mapped[int | None] = mapped_column(ForeignKey("workers.id", ondelete="SET NULL"))
    chunk_id: Mapped[int | None] = mapped_column(ForeignKey("range_chunks.id", ondelete="SET NULL"))
    external_id: Mapped[int | None] = mapped_column(BigInteger)
    operation: Mapped[str] = mapped_column(String(64))
    result: Mapped[OperationResult] = mapped_column(status_enum(OperationResult, "event_result"))
    error_code: Mapped[str | None] = mapped_column(String(64))
    message: Mapped[str | None] = mapped_column(Text)
    details: Mapped[dict[str, Any] | None] = mapped_column(JSONB)


class AuditLog(Model):
    """Действия пользователей. Секреты в details не пишем (маскирование в задаче 6.22)."""

    __tablename__ = "audit_log"
    __table_args__ = (
        Index("ix_audit_log_ts", "ts"),
        # ON DELETE SET NULL при удалении пользователя
        Index("ix_audit_log_user_id", "user_id", postgresql_where=text("user_id IS NOT NULL")),
    )

    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    # Копия имени: запись остаётся понятной после удаления пользователя и при неудачном входе
    username: Mapped[str | None] = mapped_column(String(100))
    action: Mapped[str] = mapped_column(String(64))
    target_type: Mapped[str | None] = mapped_column(String(32))
    target_id: Mapped[str | None] = mapped_column(String(64))
    result: Mapped[OperationResult] = mapped_column(status_enum(OperationResult, "audit_result"))
    ip: Mapped[str | None] = mapped_column(INET)
    details: Mapped[dict[str, Any] | None] = mapped_column(JSONB)


class Server(Model):
    """Сервер, куда координатор по SSH ставит агента (этап 9).

    Доступ (пароль или SSH-ключ) только зашифрованный (`secret_enc`, см. credentials.py) и
    никогда не отдаётся API. Отпечаток хоста пинится: подтверждённый ключ в `host_key`,
    увиденный в последний раз и ещё не подтверждённый в `pending_host_key`.
    """

    __tablename__ = "servers"
    __table_args__ = (
        CheckConstraint(column("port").between(1, 65535), name="port_range"),
        CheckConstraint(column("threads") > 0, name="threads_positive"),
        CheckConstraint(func.length(column("name")) > 0, name="name_not_empty"),
    )

    # Имя сервера = имя агента (WORKER_NAME) после деплоя
    name: Mapped[str] = mapped_column(String(100), unique=True)
    host: Mapped[str] = mapped_column(String(255))
    port: Mapped[int] = mapped_column(Integer, default=22, server_default=text("22"))
    ssh_user: Mapped[str] = mapped_column(String(64))
    auth_type: Mapped[ServerAuthType] = mapped_column(
        status_enum(ServerAuthType, "server_auth_type")
    )
    secret_enc: Mapped[str] = mapped_column(Text)
    host_key: Mapped[str | None] = mapped_column(Text)
    host_key_fingerprint: Mapped[str | None] = mapped_column(String(100))
    host_key_confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    pending_host_key: Mapped[str | None] = mapped_column(Text)
    pending_fingerprint: Mapped[str | None] = mapped_column(String(100))
    threads: Mapped[int] = mapped_column(Integer, default=16, server_default=text("16"))
    # Разрешённые переопределения среды агента (TARGET_BASE_URL, DOWNLOAD_MAX_HEIGHT и т. п.)
    agent_settings: Mapped[dict[str, Any]] = mapped_column(
        JSONB, default=dict, server_default=text("'{}'::jsonb")
    )
    status: Mapped[ServerStatus] = mapped_column(
        status_enum(ServerStatus, "server_status"),
        default=ServerStatus.NEW,
        server_default=ServerStatus.NEW.value,
    )
    check_info: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    agent_version: Mapped[str | None] = mapped_column(String(50))
    deployed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    deploy_log: Mapped[str | None] = mapped_column(Text)
    last_error: Mapped[str | None] = mapped_column(Text)
    created_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    worker_id: Mapped[int | None] = mapped_column(ForeignKey("workers.id", ondelete="SET NULL"))
