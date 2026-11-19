"""Настройки координатора из переменных окружения. Секреты в коде не хранятся."""

from functools import lru_cache
from pathlib import Path
from typing import Self
from urllib.parse import urlsplit

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from shared.config import HARD_MAX_RPS
from shared.s3 import S3Config

from coordinator.credentials import validate_key
from coordinator.ssh.unit import S3Env


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # Содержат пароли, поэтому SecretStr: в repr и логах они не светятся.
    database_url: SecretStr
    redis_url: SecretStr = SecretStr("redis://localhost:6379/0")
    # Общий секрет регистрации агентов. Без него register отвечает 503: открытая регистрация
    # позволила бы любому занять имя worker-01 и получить его токен.
    agent_enrollment_key: SecretStr | None = None
    # Как часто агент шлёт heartbeat; координатор сообщает это число при регистрации.
    heartbeat_interval_s: float = Field(default=5.0, gt=0)
    # Аренда блока: три пропущенных heartbeat и запас (см. DEFAULT_LEASE_SECONDS в repo/chunks.py)
    lease_seconds: int = Field(default=30, gt=0)
    # Сколько раз блок можно выдать, прежде чем после fail он станет failed, а не вернётся в очередь
    chunk_max_attempts: int = Field(default=3, ge=1)
    # Сколько хранить ответ на запрос агента с idempotency_key (повтор вернёт тот же ответ)
    idempotency_ttl_s: int = Field(default=600, gt=0)
    # Агенту с меньшим свободным местом блоки не выдаются. По умолчанию хватает на пару видео по
    # 1-1,5 ГБ (файл, дорожки и склейка занимают место одновременно); на учебном стенде меньше.
    min_free_space_mb: int = Field(default=1024, ge=0)
    # Сколько агенту ждать, если свободных блоков нет (ответ lease: «подожди N секунд»)
    lease_idle_wait_s: float = Field(default=5.0, gt=0)
    # Общий RPS на цель делится поровну между агентами онлайн; потолок HARD_MAX_RPS зашит в shared
    total_rps: float = Field(default=30.0, gt=0, le=HARD_MAX_RPS)
    # После ротации токена прежний действует ещё столько секунд (агент берёт новый из heartbeat)
    token_rotation_grace_s: float = Field(default=12.0, gt=0)
    # Вход пользователей (6.18). Без JWT_SECRET вход выключен (503): ключ не имеет значения по
    # умолчанию. Короткий ключ подбирается, поэтому минимум 32 символа.
    jwt_secret: SecretStr | None = None
    jwt_ttl_s: int = Field(default=1800, gt=0)
    # Потолок сессии от ввода пароля: пока пользователь активен, токен продлевается (/auth/refresh),
    # но не дольше этого срока. Потом нужен пароль.
    jwt_max_session_s: int = Field(default=28800, gt=0)
    # Cookie только по HTTPS; для разработки по голому http можно выключить
    cookie_secure: bool = True
    # Подбор пароля: столько неудач подряд с одного адреса на один логин, и вход закрыт на срок
    login_max_failures: int = Field(default=5, ge=1)
    login_lockout_s: int = Field(default=300, gt=0)
    # Ключ шифрования доступа к серверам (пароли и SSH-ключи в БД, этап 9). Один ключ Fernet или
    # несколько через запятую: первым шифруем, всеми расшифровываем (так ключ меняют без простоя).
    # Без него страница «Серверы» выключена (503). Сменить JWT_SECRET доступ не ломает.
    credentials_key: SecretStr | None = None
    # Деплой агентов по SSH (этап 9): адрес координатора, который получит агент на сервере (его
    # должно быть видно оттуда), сертификат, которому агент будет верить, и каталог с артефактом
    agent_coordinator_url: str = "https://proxy:8443"
    agent_ca_file: Path | None = Path("/certs/agent-ca.crt")
    agent_dist_dir: Path = Path("/app/agent-dist")
    # Настройки по умолчанию для агентов, развёрнутых по SSH (этап 12): подставляются в agent.env,
    # если соответствующее поле в форме «Добавить сервер» пустое; значение из формы главнее.
    # Пустое значение = не задано (тогда агент берёт свой дефолт из кода, то есть мок).
    agent_target_base_url: str = ""
    agent_allowed_target_hosts: str = ""
    agent_download_max_height: int | None = None
    agent_storage_limit_mb: int | None = None
    agent_min_free_space_mb: int | None = None
    # Сколько ждать, пока развёрнутый агент зарегистрируется и пришлёт heartbeat
    deploy_register_timeout_s: float = Field(default=90.0, gt=0)
    # Хранилище видео (этап 11). Координатор только подписывает ссылки на чтение,
    # в хранилище не ходит, поэтому ему нужен читающий ключ. Без endpoint или ключа просмотр
    # выключен (503).
    s3_endpoint: str = ""
    s3_bucket: str = "videos"
    s3_region: str = "garage"
    s3_read_key_id: str = ""
    s3_read_secret: SecretStr | None = None
    # Сколько живёт ссылка на просмотр
    s3_presign_ttl_s: int = Field(default=3600, ge=60, le=86400)
    # Потолок бакета, ГБ (тот же S3_BUCKET_MAX_GB, что у garage-init): знаменатель полоски
    # «хранилище занято» в боковой панели. Пусто: потолок неизвестен, полоска без процентов.
    s3_bucket_max_gb: int | None = Field(default=None, ge=1)
    # Заливка у агентов, развёрнутых по SSH (11.13): им передаётся агентский ключ, а ходят они через
    # nginx (`{AGENT_COORDINATOR_URL}/s3`). Включается флагом: без него (стенд без Garage) агенты на
    # серверах заливать не пытаются.
    s3_agent_uploads: bool = False
    s3_agent_key_id: str = ""
    s3_agent_secret: SecretStr | None = None

    # Логи: уровень и включение JSON-логов (в тестах выключено, чтобы не трогать их перехват)
    log_level: str = "INFO"
    configure_logs: bool = True
    # Снимок агента в Redis живёт три heartbeat: пропал агент, пропал и снимок
    worker_state_ttl_s: int = Field(default=15, gt=0)
    # Reaper (фоновая уборка за пропавшими агентами): как часто работает, через сколько пропущенных
    # heartbeat агент считается offline и сколько загрузка может молчать, прежде чем станет failed
    reaper_enabled: bool = True
    reaper_interval_s: float = Field(default=5.0, gt=0)
    worker_offline_after_missed: int = Field(default=2, ge=1)
    download_stale_s: float = Field(default=60.0, gt=0)
    # Сколько раз потерянную загрузку элемента пробуют снова, прежде чем элемент станет failed
    download_max_attempts: int = Field(default=3, ge=1)
    # `found` старше этого срока считается брошенным и раздаётся агентам (5.16a); раньше его ещё
    # держит в очереди нашедший агент (файлы по 1 ГБ в очереди ждут минуты)
    orphan_found_after_s: float = Field(default=300.0, gt=0)
    # Первый проход после старта координатора откладывается: пока он был недоступен, агенты не
    # могли прислать heartbeat, и их аренды выглядят истёкшими. Живые агенты успеют их продлить.
    reaper_startup_grace_s: float = Field(default=15.0, ge=0)

    # Producer: дорезает блоки у выполняющихся заданий, пока свободных меньше запаса
    # (`producer_reserve_per_agent` на каждого агента online)
    producer_enabled: bool = True
    producer_interval_s: float = Field(default=5.0, gt=0)
    producer_reserve_per_agent: int = Field(default=2, ge=1)

    # Фоновый проход по заданиям: pausing -> paused, stopping -> stopped (и автозавершение, 6.08)
    lifecycle_enabled: bool = True
    lifecycle_interval_s: float = Field(default=2.0, gt=0)

    # Агрегатор живых цифр (6.15): скорость, ETA и счётчики в Redis, рассылка подписчикам SSE
    aggregator_enabled: bool = True
    aggregator_interval_s: float = Field(default=2.0, gt=0)

    # Снимки ресурсов агентов в worker_metrics (6.17)
    metrics_enabled: bool = True
    metrics_interval_s: float = Field(default=30.0, gt=0)
    metrics_retention_days: int = Field(default=7, ge=1)

    @field_validator("s3_agent_uploads", mode="before")
    @classmethod
    def _empty_flag_is_off(cls, value: object) -> object:
        # compose подставляет пустую строку, когда AGENT_S3_ENDPOINT не задан (стенд без хранилища)
        return False if isinstance(value, str) and not value.strip() else value

    @field_validator(
        "agent_download_max_height",
        "agent_storage_limit_mb",
        "agent_min_free_space_mb",
        mode="before",
    )
    @classmethod
    def _empty_number_is_unset(cls, value: object) -> object:
        # пустая строка из compose или .env значит «не задано»
        return None if isinstance(value, str) and not value.strip() else value

    @property
    def agent_defaults(self) -> dict[str, str]:
        """Заданные настройки по умолчанию для агентов в виде ключей agent.env."""
        raw: dict[str, object] = {
            "TARGET_BASE_URL": self.agent_target_base_url.strip(),
            "ALLOWED_TARGET_HOSTS": self.agent_allowed_target_hosts.strip(),
            "DOWNLOAD_MAX_HEIGHT": self.agent_download_max_height,
            "STORAGE_LIMIT_MB": self.agent_storage_limit_mb,
            "MIN_FREE_SPACE_MB": self.agent_min_free_space_mb,
        }
        return {key: str(value) for key, value in raw.items() if value not in ("", None)}

    @field_validator("s3_bucket_max_gb", mode="before")
    @classmethod
    def _empty_bucket_limit_is_unset(cls, value: object) -> object:
        return None if isinstance(value, str) and not value.strip() else value

    @field_validator("credentials_key", "s3_read_secret", "s3_agent_secret", mode="before")
    @classmethod
    def _empty_key_is_unset(cls, value: object) -> object:
        # пустая строка из compose или .env.example значит «ключа нет», а не «ключ пустой»
        return None if isinstance(value, str) and not value.strip() else value

    @property
    def s3(self) -> S3Config | None:
        """Настройки подписи ссылок; None, пока хранилище не настроено."""
        if not (self.s3_endpoint and self.s3_read_key_id and self.s3_read_secret):
            return None
        return S3Config(
            endpoint=self.s3_endpoint,
            bucket=self.s3_bucket,
            access_key=self.s3_read_key_id,
            secret_key=self.s3_read_secret.get_secret_value(),
            region=self.s3_region,
        )

    @property
    def s3_admin(self) -> S3Config | None:
        """Доступ на запись для удаления видео (11.18): внутренний адрес и агентский ключ."""
        if not (self.s3_endpoint and self.s3_agent_key_id and self.s3_agent_secret):
            return None
        return S3Config(
            endpoint=self.s3_endpoint,
            bucket=self.s3_bucket,
            access_key=self.s3_agent_key_id,
            secret_key=self.s3_agent_secret.get_secret_value(),
            region=self.s3_region,
        )

    @property
    def agent_s3(self) -> S3Env | None:
        """Настройки заливки для агента на сервере; None, если выключено или не хватает данных."""
        if not (
            self.s3_agent_uploads
            and self.s3_endpoint
            and self.s3_agent_key_id
            and self.s3_agent_secret
        ):
            return None
        return S3Env(
            endpoint=self.agent_coordinator_url.rstrip("/") + "/s3",
            bucket=self.s3_bucket,
            access_key=self.s3_agent_key_id,
            secret_key=self.s3_agent_secret.get_secret_value(),
            region=self.s3_region,
            sign_host=urlsplit(self.s3_endpoint).netloc,
        )

    @property
    def min_free_bytes(self) -> int:
        return self.min_free_space_mb * 1024 * 1024

    @property
    def worker_offline_after_s(self) -> float:
        return self.heartbeat_interval_s * self.worker_offline_after_missed

    @model_validator(mode="after")
    def _check_urls(self) -> Self:
        if not self.database_url.get_secret_value().startswith("postgresql+asyncpg://"):
            raise ValueError("DATABASE_URL must start with postgresql+asyncpg://")
        if not self.redis_url.get_secret_value().startswith(("redis://", "rediss://")):
            raise ValueError("REDIS_URL must start with redis:// or rediss://")
        if self.jwt_secret is not None:
            secret = self.jwt_secret.get_secret_value()
            if len(secret) < 32:
                raise ValueError("JWT_SECRET must be at least 32 characters")
            if secret.startswith("change-me"):
                raise ValueError("JWT_SECRET is still the placeholder from .env.example")
        if self.credentials_key is not None:
            validate_key(self.credentials_key.get_secret_value())
        if self.jwt_max_session_s < self.jwt_ttl_s:
            raise ValueError("JWT_MAX_SESSION_S must not be less than JWT_TTL_S")
        if (
            self.agent_enrollment_key is not None
            and not self.agent_enrollment_key.get_secret_value()
        ):
            raise ValueError(
                "AGENT_ENROLLMENT_KEY must not be empty (unset it to disable register)"
            )
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()  # type: ignore[call-arg]  # database_url приходит из env
