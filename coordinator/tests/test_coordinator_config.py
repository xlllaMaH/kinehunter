import pytest
from coordinator.config import Settings
from pydantic import ValidationError

DB_URL = "postgresql+asyncpg://user:s3cret-pass@localhost:5432/db"


def make(**env: str) -> Settings:
    # _env_file=None: тесты не должны читать настоящий .env разработчика
    return Settings(_env_file=None, **{k.lower(): v for k, v in env.items()})  # type: ignore[arg-type]


@pytest.fixture(autouse=True)
def clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("REDIS_URL", raising=False)


def test_database_url_is_required() -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None)  # type: ignore[call-arg]


def test_values_are_read_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATABASE_URL", DB_URL)
    monkeypatch.setenv("REDIS_URL", "rediss://cache:6380/1")
    settings = Settings(_env_file=None)  # type: ignore[call-arg]
    assert settings.database_url.get_secret_value() == DB_URL
    assert settings.redis_url.get_secret_value() == "rediss://cache:6380/1"


def test_redis_url_has_local_default() -> None:
    assert make(database_url=DB_URL).redis_url.get_secret_value() == "redis://localhost:6379/0"


@pytest.mark.parametrize(
    "url", ["postgresql://u:p@h/db", "postgresql+psycopg://u:p@h/db", "mysql://u:p@h/db", ""]
)
def test_database_url_must_use_asyncpg(url: str) -> None:
    with pytest.raises(ValidationError):
        make(database_url=url)


@pytest.mark.parametrize("url", ["http://cache:6379", "localhost:6379", ""])
def test_redis_url_must_use_redis_scheme(url: str) -> None:
    with pytest.raises(ValidationError):
        make(database_url=DB_URL, redis_url=url)


def test_secrets_do_not_leak_into_repr_or_str() -> None:
    settings = make(database_url=DB_URL, redis_url="redis://:redis-pass@cache:6379/0")
    text = repr(settings) + str(settings) + settings.model_dump_json()
    assert "s3cret-pass" not in text
    assert "redis-pass" not in text


def test_enrollment_key_is_optional_and_hidden(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATABASE_URL", DB_URL)
    assert Settings(_env_file=None).agent_enrollment_key is None  # type: ignore[call-arg]
    monkeypatch.setenv("AGENT_ENROLLMENT_KEY", "very-secret-key")
    settings = Settings(_env_file=None)  # type: ignore[call-arg]
    assert settings.agent_enrollment_key is not None
    assert settings.agent_enrollment_key.get_secret_value() == "very-secret-key"
    assert "very-secret-key" not in repr(settings)


def test_an_empty_enrollment_key_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATABASE_URL", DB_URL)
    monkeypatch.setenv("AGENT_ENROLLMENT_KEY", "")
    with pytest.raises(ValidationError, match="AGENT_ENROLLMENT_KEY"):
        Settings(_env_file=None)  # type: ignore[call-arg]


def test_heartbeat_interval_defaults_to_five_seconds_and_must_be_positive(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DATABASE_URL", DB_URL)
    assert Settings(_env_file=None).heartbeat_interval_s == 5.0  # type: ignore[call-arg]
    monkeypatch.setenv("HEARTBEAT_INTERVAL_S", "0")
    with pytest.raises(ValidationError):
        Settings(_env_file=None)  # type: ignore[call-arg]


def test_lease_rps_and_snapshot_settings_have_safe_defaults(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DATABASE_URL", DB_URL)
    settings = Settings(_env_file=None)  # type: ignore[call-arg]
    assert (settings.lease_seconds, settings.total_rps, settings.worker_state_ttl_s) == (
        30,
        30.0,
        15,
    )


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("LEASE_SECONDS", "0"),
        ("TOTAL_RPS", "0"),
        ("TOTAL_RPS", "100.5"),
        ("WORKER_STATE_TTL_S", "-1"),
    ],
)
def test_lease_rps_and_snapshot_settings_are_validated(
    monkeypatch: pytest.MonkeyPatch, name: str, value: str
) -> None:
    monkeypatch.setenv("DATABASE_URL", DB_URL)
    monkeypatch.setenv(name, value)
    with pytest.raises(ValidationError):
        Settings(_env_file=None)  # type: ignore[call-arg]


def test_the_idle_wait_defaults_to_five_seconds_and_must_be_positive(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DATABASE_URL", DB_URL)
    assert Settings(_env_file=None).lease_idle_wait_s == 5.0  # type: ignore[call-arg]
    monkeypatch.setenv("LEASE_IDLE_WAIT_S", "0")
    with pytest.raises(ValidationError):
        Settings(_env_file=None)  # type: ignore[call-arg]


def test_chunk_max_attempts_defaults_to_three_and_must_be_at_least_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DATABASE_URL", DB_URL)
    assert Settings(_env_file=None).chunk_max_attempts == 3  # type: ignore[call-arg]
    monkeypatch.setenv("CHUNK_MAX_ATTEMPTS", "0")
    with pytest.raises(ValidationError):
        Settings(_env_file=None)  # type: ignore[call-arg]


def test_idempotency_ttl_defaults_to_ten_minutes_and_must_be_positive(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DATABASE_URL", DB_URL)
    assert Settings(_env_file=None).idempotency_ttl_s == 600  # type: ignore[call-arg]
    monkeypatch.setenv("IDEMPOTENCY_TTL_S", "0")
    with pytest.raises(ValidationError):
        Settings(_env_file=None)  # type: ignore[call-arg]


def test_s3_is_off_without_a_read_key() -> None:
    assert make(DATABASE_URL=DB_URL).s3 is None
    # пустой секрет из compose значит «не задан»
    assert make(DATABASE_URL=DB_URL, S3_ENDPOINT="http://garage:3900", S3_READ_SECRET="").s3 is None


def test_s3_config_signs_with_the_internal_host() -> None:
    cfg = make(
        DATABASE_URL=DB_URL,
        S3_ENDPOINT="http://garage:3900",
        S3_READ_KEY_ID="GKread",
        S3_READ_SECRET="read-secret",
    ).s3
    assert cfg is not None
    assert (cfg.bucket, cfg.region, cfg.host) == ("videos", "garage", "garage:3900")
    assert "read-secret" not in repr(cfg)


def test_agent_s3_is_off_unless_enabled_and_complete() -> None:
    full = {
        "DATABASE_URL": DB_URL,
        "S3_ENDPOINT": "http://garage:3900",
        "S3_AGENT_KEY_ID": "GKagent0123456789",
        "S3_AGENT_SECRET": "agent-secret-0123456789",
    }
    assert make(**full).agent_s3 is None  # флаг выключен
    on = full | {"S3_AGENT_UPLOADS": "true"}
    assert make(**on).agent_s3 is not None
    assert make(**(on | {"S3_AGENT_SECRET": ""})).agent_s3 is None
    assert make(**(on | {"S3_ENDPOINT": ""})).agent_s3 is None


def test_agent_s3_goes_through_the_proxy_and_signs_the_storage_host() -> None:
    cfg = make(
        DATABASE_URL=DB_URL,
        S3_ENDPOINT="http://garage:3900",
        S3_AGENT_KEY_ID="GKagent0123456789",
        S3_AGENT_SECRET="agent-secret-0123456789",
        S3_AGENT_UPLOADS="true",
        AGENT_COORDINATOR_URL="https://coordinator.example:8443/",
    ).agent_s3
    assert cfg is not None
    assert cfg.endpoint == "https://coordinator.example:8443/s3"  # без двойного слэша
    assert (cfg.sign_host, cfg.bucket, cfg.access_key) == (
        "garage:3900",
        "videos",
        "GKagent0123456789",
    )
    assert "agent-secret" not in repr(cfg)


def test_an_empty_uploads_flag_from_compose_means_off_and_does_not_break_startup() -> None:
    # `make up` без хранилища: compose передаёт S3_AGENT_UPLOADS="" (${AGENT_S3_ENDPOINT:+true})
    assert make(DATABASE_URL=DB_URL, S3_AGENT_UPLOADS="").s3_agent_uploads is False
    assert make(DATABASE_URL=DB_URL, S3_AGENT_UPLOADS="true").s3_agent_uploads is True


def test_agent_defaults_are_empty_unless_set() -> None:
    assert make(DATABASE_URL=DB_URL).agent_defaults == {}
    # пустые строки из compose значат «не задано», а не ошибку
    blank = make(
        DATABASE_URL=DB_URL,
        AGENT_TARGET_BASE_URL="",
        AGENT_ALLOWED_TARGET_HOSTS=" ",
        AGENT_DOWNLOAD_MAX_HEIGHT="",
        AGENT_STORAGE_LIMIT_MB="",
        AGENT_MIN_FREE_SPACE_MB="",
    )
    assert blank.agent_defaults == {}


def test_agent_defaults_become_agent_env_keys() -> None:
    settings = make(
        DATABASE_URL=DB_URL,
        AGENT_TARGET_BASE_URL="https://kinescope.io",
        AGENT_ALLOWED_TARGET_HOSTS="kinescope.io,*.kinescopecdn.net",
        AGENT_DOWNLOAD_MAX_HEIGHT="144",
        AGENT_STORAGE_LIMIT_MB="18000",
        AGENT_MIN_FREE_SPACE_MB="0",
    )
    assert settings.agent_defaults == {
        "TARGET_BASE_URL": "https://kinescope.io",
        "ALLOWED_TARGET_HOSTS": "kinescope.io,*.kinescopecdn.net",
        "DOWNLOAD_MAX_HEIGHT": "144",
        "STORAGE_LIMIT_MB": "18000",
        "MIN_FREE_SPACE_MB": "0",  # ноль это заданное значение, а не «не задано»
    }


def test_a_value_from_the_server_form_beats_the_default() -> None:
    from coordinator.services.servers import effective_agent_settings

    settings = make(
        DATABASE_URL=DB_URL,
        AGENT_TARGET_BASE_URL="https://kinescope.io",
        AGENT_DOWNLOAD_MAX_HEIGHT="144",
        AGENT_STORAGE_LIMIT_MB="18000",
    )
    merged = effective_agent_settings(settings, {"DOWNLOAD_MAX_HEIGHT": 720})
    assert merged == {
        "TARGET_BASE_URL": "https://kinescope.io",
        "DOWNLOAD_MAX_HEIGHT": "720",
        "STORAGE_LIMIT_MB": "18000",
    }
    assert effective_agent_settings(settings, None)["TARGET_BASE_URL"] == "https://kinescope.io"


def test_a_bad_default_is_caught_when_the_agent_env_is_built() -> None:
    from coordinator.services.servers import ServerFlowError, effective_agent_settings

    bad = make(DATABASE_URL=DB_URL, AGENT_TARGET_BASE_URL="ftp://example.com")
    with pytest.raises(ServerFlowError):
        effective_agent_settings(bad, {})
    with pytest.raises(ValidationError):
        make(DATABASE_URL=DB_URL, AGENT_DOWNLOAD_MAX_HEIGHT="abc")
