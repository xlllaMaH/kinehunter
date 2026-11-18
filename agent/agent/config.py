"""Настройки агента из переменных окружения. Секреты в коде и логах не хранятся."""

from pathlib import Path
from typing import Self
from urllib.parse import urlsplit

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from shared.config import TargetNotAllowedError, check_target_url


class AgentSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=None, extra="ignore", populate_by_name=True)

    worker_name: str = Field(min_length=1, max_length=100)
    coordinator_url: str
    # Файл с сертификатом координатора (самоподписанный): агент верит именно ему, а не системным
    # центрам. Без файла проверка идёт по системным (обычный HTTPS с настоящим сертификатом).
    coordinator_ca_file: Path | None = None
    # Столько проверок id и загрузок агент ведёт одновременно (задаёт стенд, см. stand.yaml)
    threads: int = Field(gt=0, le=1024)
    storage_path: Path
    # Общий ключ регистрации: SecretStr, чтобы он не попал в repr и логи
    enrollment_key: SecretStr = Field(validation_alias="AGENT_ENROLLMENT_KEY")
    # Цель запросов. Хост должен быть в ALLOWED_TARGET_HOSTS (по умолчанию только mock)
    target_base_url: str = "http://mock:8001"
    # Сколько видео качается одновременно и сколько найденных ждёт очереди на скачивание
    download_workers: int = Field(default=2, gt=0, le=64)
    download_queue_limit: int = Field(default=200, gt=0, le=100_000)
    # Какую долю общего лимита запросов может занимать скачивание файлов; остальное остаётся
    # проверке id, а пока файлов нет, проверка использует всё
    download_rps_share: float = Field(default=0.3, gt=0, le=1)
    # Ниже этого свободного места (МБ) агент не берёт новые блоки; координатор по тому же порогу
    # не выдаёт блок (MIN_FREE_SPACE_MB в его настройках). На стенде 100, для настоящего сайта ~5000
    min_free_space_mb: int = Field(default=1024, ge=0)
    # Сколько места (МБ) агент считает своим под скачанные файлы; 0 = без лимита (весь диск).
    # С лимитом занято столько, сколько весят его файлы, а порог свободного места считается от него.
    storage_limit_mb: int = Field(default=0, ge=0)
    # Как часто свободный агент спрашивает у координатора брошенные загрузки (секунды)
    pickup_interval_s: float = Field(default=15.0, gt=0)
    # Качество не выше этой высоты кадра (1080 = лучшее из того, что отдаёт сайт)
    download_max_height: int = Field(default=1080, ge=144, le=4320)
    # Порт метрик Prometheus (8.02) внутри сети compose; 0 выключает сервер метрик
    metrics_port: int = Field(default=9101, ge=0, le=65535)
    # Хранилище видео S3 (этап 11). Без S3_ENDPOINT и ключа заливка выключена: видео остаются на
    # томе агента. S3_SIGN_HOST нужен, когда агент идёт через nginx (`https://хост/s3`):
    # подписывается Host хранилища (`garage:3900`), а не адрес прокси.
    s3_endpoint: str = ""
    s3_bucket: str = "videos"
    s3_region: str = "garage"
    s3_access_key_id: str = ""
    s3_secret: SecretStr | None = None
    s3_sign_host: str = ""
    # Удалять ли видео с тома агента после проверенной заливки и записи у координатора: место на
    # агенте освобождается, единственная копия остаётся в хранилище. Работает только вместе с
    # заливкой (без S3_ENDPOINT ничего не удаляется). По умолчанию включено (решение 2026-11-18).
    delete_local_after_upload: bool = True
    # Снимать кадр-превью (ffmpeg) и заливать рядом с видео; без ffmpeg превью просто не будет
    upload_thumbnails: bool = True
    upload_workers: int = Field(default=2, ge=1, le=16)
    # Как часто сканер тома ищет готовые видео без заливки (секунды)
    upload_rescan_s: float = Field(default=300.0, gt=0)
    log_level: str = "INFO"

    @field_validator("worker_name")
    @classmethod
    def _strip_name(cls, value: str) -> str:
        name = value.strip()
        if not name:
            raise ValueError("WORKER_NAME must not be blank")
        return name

    @field_validator("coordinator_url", "target_base_url")
    @classmethod
    def _http_url(cls, value: str) -> str:
        parts = urlsplit(value)
        if parts.scheme not in {"http", "https"} or not parts.hostname:
            raise ValueError("must be an http(s) URL with a host")
        return value.rstrip("/")

    @field_validator("s3_secret", mode="before")
    @classmethod
    def _empty_secret_is_unset(cls, value: object) -> object:
        return None if isinstance(value, str) and not value.strip() else value

    @property
    def s3_enabled(self) -> bool:
        return bool(self.s3_endpoint and self.s3_access_key_id and self.s3_secret)

    @field_validator("log_level")
    @classmethod
    def _log_level(cls, value: str) -> str:
        level = value.upper()
        if level not in {"DEBUG", "INFO", "WARNING", "ERROR"}:
            raise ValueError("LOG_LEVEL must be DEBUG, INFO, WARNING or ERROR")
        return level

    @model_validator(mode="after")
    def _target_is_allowed(self) -> Self:
        # Агент не должен даже стартовать с целью вне ALLOWED_TARGET_HOSTS
        try:
            check_target_url(self.target_base_url)
        except TargetNotAllowedError as exc:
            raise ValueError(f"TARGET_BASE_URL: {exc}") from exc
        return self


def load_settings() -> AgentSettings:
    return AgentSettings()  # type: ignore[call-arg]  # поля приходят из env
