"""Математика скорости и ETA (6.15)."""

import pytest
from coordinator.domain.speed import ema, eta_seconds, rate


def test_rate_is_delta_per_second_and_never_negative() -> None:
    assert rate(100, 2) == 50
    assert rate(-30, 2) == 0  # блок вернулся в очередь: счётчик упал
    assert rate(10, 0) == 0


def test_ema_starts_from_the_first_sample_and_smooths_jumps() -> None:
    assert ema(None, 10) == 10
    assert ema(10, 20, alpha=0.5) == 15
    value: float | None = 100
    for _ in range(20):
        value = ema(value, 0)
    assert value is not None and value < 0.1  # скачок вниз почти забыт за 20 замеров


@pytest.mark.parametrize(
    ("remaining", "speed", "expected"),
    [
        (100, 10, 10),
        (0, 10, 0),
        (None, 10, None),
        (100, 0, None),
        (5, 2, 2),
        # скорость затухла после остановки, но не равна нулю: ETA нет, а не 10^50 секунд
        (3000, 1e-45, None),
        (3000, 0.0009, None),
        (1000, 0.001, 1_000_000),
    ],
)
def test_eta(remaining: int | None, speed: float, expected: int | None) -> None:
    assert eta_seconds(remaining, speed) == expected
