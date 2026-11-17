"""Скорость и ETA для живых цифр (6.15). Чистая математика, без БД и Redis."""

# Вес нового замера в сглаженной скорости: за три-четыре замера скачок почти забывается
EMA_ALPHA = 0.4


def ema(previous: float | None, sample: float, alpha: float = EMA_ALPHA) -> float:
    """Экспоненциальное сглаживание. Без прежнего значения берётся сам замер."""
    if previous is None:
        return sample
    return alpha * sample + (1 - alpha) * previous


def rate(delta: float, seconds: float) -> float:
    """Скорость за интервал. Счётчик не может убывать (возврат блока): минус считается нулём."""
    if seconds <= 0:
        return 0.0
    return max(0.0, delta) / seconds


def eta_seconds(remaining: int | None, speed: float) -> int | None:
    """Сколько секунд осталось. None: диапазон бесконечный или скорость нулевая."""
    if remaining is None or speed <= 0:
        return None
    return int(remaining / speed)
