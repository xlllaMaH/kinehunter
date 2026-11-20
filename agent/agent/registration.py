"""Регистрация агента при старте: повторяется, пока координатор недоступен, но не бесконечно.

Недоступный координатор (ещё не поднялся, перезапускается) это временная беда: агент ждёт с
нарастающей паузой. Отказ координатора (неверный ключ регистрации, неверный запрос) это ошибка
настройки: повторять бесполезно, агент останавливается с понятным сообщением.
"""

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable
from importlib.metadata import PackageNotFoundError, version

from shared.protocol import RegisterResponse, ResourceSnapshot

from agent.client import CoordinatorClient, CoordinatorError, TransientError
from agent.config import AgentSettings

logger = logging.getLogger("agent.registration")

MAX_PAUSE_S = 30.0


class RegistrationRefusedError(Exception):
    """Координатор отверг регистрацию: повторять бессмысленно, нужно исправить настройки."""


def agent_version() -> str:
    try:
        return version("vd-agent")
    except PackageNotFoundError:
        return "0.0.0"


async def wait_or_stop(stop: asyncio.Event, seconds: float) -> bool:
    """Ждёт `seconds` секунд или сигнала остановки. True, если пора остановиться."""
    with contextlib.suppress(TimeoutError):
        await asyncio.wait_for(stop.wait(), timeout=seconds)
    return stop.is_set()


async def register(
    client: CoordinatorClient,
    settings: AgentSettings,
    stop: asyncio.Event,
    *,
    resources: Callable[[], Awaitable[ResourceSnapshot | None]] | None = None,
    pause: Callable[[asyncio.Event, float], Awaitable[bool]] = wait_or_stop,
) -> RegisterResponse | None:
    """Регистрирует агента и возвращает ответ; None, если остановили до успеха.

    Бросает RegistrationRefusedError, если координатор отверг регистрацию.
    """
    attempt = 0
    while not stop.is_set():
        snapshot = await resources() if resources is not None else None
        try:
            response = await client.register(
                settings.worker_name, settings.threads, agent_version(), snapshot
            )
        except TransientError:
            delay = min(MAX_PAUSE_S, 2.0**attempt)
            logger.warning("coordinator is unavailable, registration retry in %.0f s", delay)
            attempt += 1
            if await pause(stop, delay):
                return None
            continue
        except CoordinatorError as exc:
            raise RegistrationRefusedError(f"registration refused: {exc}") from exc
        logger.info(
            "registered as %s (worker_id=%d, heartbeat every %.0f s)",
            settings.worker_name,
            response.worker_id,
            response.heartbeat_interval_s,
        )
        return response
    return None
