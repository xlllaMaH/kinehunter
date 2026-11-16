"""Деление общего лимита запросов в секунду между агентами (5.13). Чистые функции, без базы."""

from collections.abc import Mapping


def split_rps(total: float, threads: Mapping[int, int]) -> dict[int, float]:
    """Квота каждого агента: `total` делится пропорционально числу потоков.

    Сумма квот равна `total`: агент с 64 потоками получает вчетверо больше, чем с 16. Агент,
    который уйдёт или придёт, меняет состав `threads`, а значит и доли остальных: вызывающий код
    считает квоты заново при каждом heartbeat, поэтому пересчёт при входе и выходе не требует
    отдельной рассылки.
    """
    if total <= 0:
        raise ValueError("total rps must be positive")
    if not threads:
        raise ValueError("there is nobody to share the rps with")
    if any(count <= 0 for count in threads.values()):
        raise ValueError("every agent must have a positive number of threads")
    weight = sum(threads.values())
    return {worker_id: total * count / weight for worker_id, count in threads.items()}
