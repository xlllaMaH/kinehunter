import pytest
from shared.config import (
    HARD_MAX_RPS,
    REAL_HOST_MAX_RPS,
    TargetNotAllowedError,
    check_target_url,
    clamp_rps,
    get_allowed_hosts,
    is_mock_target,
    rps_ceiling,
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


MASKED = {"ALLOWED_TARGET_HOSTS": "kinescope.io,*.kinescopecdn.net"}


@pytest.mark.parametrize(
    "url",
    [
        "https://kinescope.io/1",
        "https://edge-ams-1.kinescopecdn.net/a/b.mp4?kcd=x",
        "https://EDGE-AMS-2.KinescopeCDN.net/a",
        "https://a.b.kinescopecdn.net/a",
    ],
)
def test_a_mask_allows_subdomains_and_exact_hosts(url: str) -> None:
    check_target_url(url, MASKED)


@pytest.mark.parametrize(
    "url",
    [
        "https://kinescopecdn.net/a",  # сама маска поддомены, а не корень
        "https://evilkinescopecdn.net/a",  # граница только по точке
        "https://kinescopecdn.net.evil.example/a",
        "https://edge.kinescopecdn.net.evil.example/a",
        "https://kinescope.io.evil.example/a",
        "https://sub.kinescope.io/a",  # точное имя маской не становится
        "http://mock:8001/a",
        "https://user@evil.example/kinescopecdn.net",
    ],
)
def test_a_mask_does_not_let_lookalike_hosts_through(url: str) -> None:
    with pytest.raises(TargetNotAllowedError):
        check_target_url(url, MASKED)


@pytest.mark.parametrize("entry", ["*", "*.", "**.net", "*net"])
def test_a_degenerate_mask_allows_nothing(entry: str) -> None:
    for url in ("https://anything.example/a", "https://a.net/a"):
        with pytest.raises(TargetNotAllowedError):
            check_target_url(url, {"ALLOWED_TARGET_HOSTS": entry})


def test_the_ceiling_is_lower_for_any_host_except_the_mock() -> None:
    assert rps_ceiling("http://mock:8001/1/master.m3u8") == HARD_MAX_RPS
    assert rps_ceiling("https://kinescope.io/123") == REAL_HOST_MAX_RPS == 50.0
    assert rps_ceiling("https://MOCK.evil.example/") == REAL_HOST_MAX_RPS
    assert rps_ceiling("not a url") == REAL_HOST_MAX_RPS  # непонятная цель получает строгий потолок


def test_clamp_rps_never_exceeds_the_ceiling_it_is_given_or_the_hard_one() -> None:
    assert clamp_rps(500.0, REAL_HOST_MAX_RPS) == REAL_HOST_MAX_RPS
    assert clamp_rps(10.0, REAL_HOST_MAX_RPS) == 10.0
    assert clamp_rps(500.0, HARD_MAX_RPS * 10) == HARD_MAX_RPS  # потолок из аргумента не поднимает


def test_clamp_rps_rejects_non_positive() -> None:
    with pytest.raises(ValueError):
        clamp_rps(0)


def test_hard_cap_cannot_be_raised_via_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HARD_MAX_RPS", "100000")
    monkeypatch.setenv("MAX_RPS", "100000")
    assert clamp_rps(100000.0) == HARD_MAX_RPS


def test_only_the_host_mock_is_the_mock_target() -> None:
    assert is_mock_target("http://mock:8001/1")
    assert is_mock_target("http://MOCK:8001")
    assert not is_mock_target("https://kinescope.io/1")
    assert not is_mock_target("http://mock.evil.example/1")
    assert not is_mock_target("not a url")
