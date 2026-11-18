from pathlib import Path

import pytest
from agent.config import AgentSettings
from pydantic import ValidationError

ENV = {
    "WORKER_NAME": "worker-01",
    "COORDINATOR_URL": "http://coordinator:8000",
    "THREADS": "16",
    "STORAGE_PATH": "/data",
    "AGENT_ENROLLMENT_KEY": "very-secret-key",
}


@pytest.fixture(autouse=True)
def clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        *ENV,
        "TARGET_BASE_URL",
        "LOG_LEVEL",
        "ALLOWED_TARGET_HOSTS",
        "DOWNLOAD_MAX_HEIGHT",
        "DOWNLOAD_RPS_SHARE",
        "MIN_FREE_SPACE_MB",
    ):
        monkeypatch.delenv(name, raising=False)


def make(monkeypatch: pytest.MonkeyPatch, **override: str | None) -> AgentSettings:
    for name, value in {**ENV, **override}.items():
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, value)
    return AgentSettings()  # type: ignore[call-arg]


def test_settings_are_read_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = make(monkeypatch)
    assert settings.worker_name == "worker-01"
    assert settings.coordinator_url == "http://coordinator:8000"
    assert settings.threads == 16
    assert settings.storage_path == Path("/data")
    assert settings.enrollment_key.get_secret_value() == "very-secret-key"


def test_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = make(monkeypatch)
    assert settings.target_base_url == "http://mock:8001"
    assert settings.log_level == "INFO"


def test_the_local_copy_is_deleted_after_upload_by_default_and_can_be_kept(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("DELETE_LOCAL_AFTER_UPLOAD", raising=False)
    assert make(monkeypatch).delete_local_after_upload is True
    assert make(monkeypatch, DELETE_LOCAL_AFTER_UPLOAD="false").delete_local_after_upload is False
    # без хранилища флаг ничего не удаляет: заливка выключена
    assert make(monkeypatch).s3_enabled is False


def test_the_enrollment_key_never_appears_in_repr_or_str(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = make(monkeypatch)
    assert "very-secret-key" not in repr(settings)
    assert "very-secret-key" not in str(settings)
    assert "very-secret-key" not in settings.model_dump_json()


@pytest.mark.parametrize("name", ["WORKER_NAME", "COORDINATOR_URL", "THREADS", "STORAGE_PATH"])
def test_required_settings_must_be_present(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    with pytest.raises(ValidationError):
        make(monkeypatch, **{name: None})


def test_the_enrollment_key_is_required(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(ValidationError, match="AGENT_ENROLLMENT_KEY"):
        make(monkeypatch, AGENT_ENROLLMENT_KEY=None)


@pytest.mark.parametrize("threads", ["0", "-1", "1025", "many", "1.5"])
def test_threads_must_be_a_sane_positive_number(
    monkeypatch: pytest.MonkeyPatch, threads: str
) -> None:
    with pytest.raises(ValidationError):
        make(monkeypatch, THREADS=threads)


@pytest.mark.parametrize("name", ["", "   "])
def test_a_blank_name_is_rejected(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    with pytest.raises(ValidationError):
        make(monkeypatch, WORKER_NAME=name)


def test_the_name_is_stripped(monkeypatch: pytest.MonkeyPatch) -> None:
    assert make(monkeypatch, WORKER_NAME="  worker-02 ").worker_name == "worker-02"


@pytest.mark.parametrize(
    "url", ["", "coordinator:8000", "ftp://coordinator", "http://", "//coordinator", "not a url"]
)
def test_the_coordinator_url_must_be_http(monkeypatch: pytest.MonkeyPatch, url: str) -> None:
    with pytest.raises(ValidationError):
        make(monkeypatch, COORDINATOR_URL=url)


def test_a_trailing_slash_is_removed_from_urls(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = make(monkeypatch, COORDINATOR_URL="https://c.example:8443/")
    assert settings.coordinator_url == "https://c.example:8443"


def test_a_target_outside_the_allowed_hosts_is_refused_at_startup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with pytest.raises(ValidationError, match="TARGET_BASE_URL"):
        make(monkeypatch, TARGET_BASE_URL="https://kinescope.io")


def test_a_target_becomes_valid_only_when_its_host_is_allowed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ALLOWED_TARGET_HOSTS", "mock,example.org")
    assert make(monkeypatch, TARGET_BASE_URL="http://example.org/").target_base_url == (
        "http://example.org"
    )


def test_the_log_level_is_normalised_and_checked(monkeypatch: pytest.MonkeyPatch) -> None:
    assert make(monkeypatch, LOG_LEVEL="debug").log_level == "DEBUG"
    with pytest.raises(ValidationError):
        make(monkeypatch, LOG_LEVEL="chatty")


def test_the_quality_cap_defaults_to_1080_and_is_read_from_the_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert make(monkeypatch).download_max_height == 1080
    assert make(monkeypatch, DOWNLOAD_MAX_HEIGHT="720").download_max_height == 720


@pytest.mark.parametrize("value", ["10", "0", "abc", "100000"])
def test_a_quality_cap_out_of_range_is_refused(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    with pytest.raises(ValidationError):
        make(monkeypatch, DOWNLOAD_MAX_HEIGHT=value)


def test_the_files_share_of_the_rate_defaults_to_a_third_and_is_bounded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert make(monkeypatch).download_rps_share == 0.3
    assert make(monkeypatch, DOWNLOAD_RPS_SHARE="0.5").download_rps_share == 0.5
    for bad in ("0", "1.5", "-1"):
        with pytest.raises(ValidationError):
            make(monkeypatch, DOWNLOAD_RPS_SHARE=bad)


def test_the_free_space_threshold_defaults_to_a_gigabyte_and_is_not_negative(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert make(monkeypatch).min_free_space_mb == 1024
    assert make(monkeypatch, MIN_FREE_SPACE_MB="100").min_free_space_mb == 100
    with pytest.raises(ValidationError):
        make(monkeypatch, MIN_FREE_SPACE_MB="-1")
