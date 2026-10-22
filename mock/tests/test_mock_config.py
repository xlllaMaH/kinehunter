import pytest
from mock.config import Settings
from pydantic import ValidationError


def test_defaults() -> None:
    settings = Settings()
    assert settings.seed == 42
    assert settings.found_ratio == 0.05
    assert settings.min_size == 64 * 1024
    assert settings.max_size == 2 * 1024 * 1024


def test_values_are_read_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MOCK_SEED", "7")
    monkeypatch.setenv("MOCK_FOUND_RATIO", "0.5")
    monkeypatch.setenv("MOCK_MIN_SIZE", "100")
    monkeypatch.setenv("MOCK_MAX_SIZE", "200")
    settings = Settings()
    assert (settings.seed, settings.found_ratio) == (7, 0.5)
    assert (settings.min_size, settings.max_size) == (100, 200)


@pytest.mark.parametrize("ratio", ["-0.1", "1.5"])
def test_found_ratio_must_be_between_0_and_1(monkeypatch: pytest.MonkeyPatch, ratio: str) -> None:
    monkeypatch.setenv("MOCK_FOUND_RATIO", ratio)
    with pytest.raises(ValidationError):
        Settings()


def test_min_size_must_not_exceed_max_size(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MOCK_MIN_SIZE", "500")
    monkeypatch.setenv("MOCK_MAX_SIZE", "100")
    with pytest.raises(ValidationError):
        Settings()


def test_sizes_must_be_positive(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MOCK_MIN_SIZE", "0")
    with pytest.raises(ValidationError):
        Settings()
