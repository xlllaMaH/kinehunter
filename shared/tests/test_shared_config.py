import pytest
from shared.config import (
    HARD_MAX_RPS,
    TargetNotAllowedError,
    check_target_url,
    clamp_rps,
    get_allowed_hosts,
)


def test_default_hosts_is_mock_only() -> None:
    assert get_allowed_hosts({}) == {"mock"}


def test_empty_env_falls_back_to_default() -> None:
    assert get_allowed_hosts({"ALLOWED_TARGET_HOSTS": " , "}) == {"mock"}


def test_hosts_are_parsed_and_normalized() -> None:
    env = {"ALLOWED_TARGET_HOSTS": " Mock , other.local "}
    assert get_allowed_hosts(env) == {"mock", "other.local"}


@pytest.mark.parametrize("url", ["http://mock/123", "https://MOCK:8001/media/1/video.mp4"])
def test_allowed_urls_pass(url: str) -> None:
    check_target_url(url, {})


@pytest.mark.parametrize(
    "url",
    [
        "http://example.com/123",
        "http://mock.evil.com/123",
        "http://mock@evil.com/123",
        "ftp://mock/123",
        "file:///etc/passwd",
        "//mock/123",
        "mock/123",
        "",
    ],
)
def test_forbidden_urls_are_rejected(url: str) -> None:
    with pytest.raises(TargetNotAllowedError):
        check_target_url(url, {})


def test_extra_host_from_env_is_allowed() -> None:
    env = {"ALLOWED_TARGET_HOSTS": "mock,other.local"}
    check_target_url("http://other.local/1", env)


def test_clamp_rps_limits_to_hard_cap() -> None:
    assert clamp_rps(5.0) == 5.0
    assert clamp_rps(HARD_MAX_RPS * 10) == HARD_MAX_RPS


def test_clamp_rps_rejects_non_positive() -> None:
    with pytest.raises(ValueError):
        clamp_rps(0)


def test_hard_cap_cannot_be_raised_via_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HARD_MAX_RPS", "100000")
    monkeypatch.setenv("MAX_RPS", "100000")
    assert clamp_rps(100000.0) == HARD_MAX_RPS
