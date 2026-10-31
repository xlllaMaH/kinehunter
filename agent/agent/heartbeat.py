"""Цикл heartbeat: сообщает координатору, что агент жив, и принимает от него лимиты и команды.

Команды приходят только в ответе на heartbeat (координатор агента не вызывает): `pause` и
`cancel`. Флаги в состоянии выставляются по последнему ответу и сбрасываются, когда команда
в ответе пропала. Недоступный координатор цикл не останавливает: следующий heartbeat через
интервал. Если токен отвергнут (агент перерегистрирован или координатор забыл его), агент
регистрируется заново и продолжает.
"""

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from shared.protocol import ActiveDownload, Command, HeartbeatResponse, ResourceSnapshot

from agent.client import CoordinatorClient, CoordinatorError, TransientError, UnauthorizedError
from agent.registration import wait_or_stop

logger = logging.getLogger("agent.heartbeat")


@dataclass
class AgentState:
    """Что координатор сообщил агенту последним heartbeat. Читают рабочие циклы."""

    threads: int
    rps_quota: float | None = None  # доля общего лимита запросов; до первого ответа неизвестна
    paused: bool = False  # не брать новые блоки
    cancel_requested: bool = False  # бросить текущий блок
    heartbeats_ok: int = 0

    def apply(self, response: HeartbeatResponse) -> None:
        self.threads = response.threads
        self.rps_quota = response.rps_quota
        self.paused = Command.PAUSE in response.commands
        self.cancel_requested = Command.CANCEL in response.commands
        self.heartbeats_ok += 1


async def heartbeat_loop(
    client: CoordinatorClient,
    state: AgentState,
    stop: asyncio.Event,
    *,
    resources: Callable[[], Awaitable[ResourceSnapshot | None]] | None = None,
    downloads: Callable[[], list[ActiveDownload]] | None = None,
    reregister: Callable[[], Awaitable[object]] | None = None,
    pause: Callable[[asyncio.Event, float], Awaitable[bool]] = wait_or_stop,
) -> None:
    """Шлёт heartbeat сразу и затем каждые `client.heartbeat_interval_s` до остановки.

    `reregister` вызывается, когда токен отвергнут; его исключения (отказ координатора)
    идут наверх и останавливают агента.
    """
    while not stop.is_set():
        started = time.monotonic()
        try:
            snapshot = await resources() if resources is not None else None
            active = downloads() if downloads is not None else []
            response = await client.heartbeat(snapshot, active)
        except UnauthorizedError:
            logger.warning("heartbeat rejected: the token is no longer valid")
            if reregister is None:
                raise
            await reregister()
            continue  # сразу новый heartbeat уже с новым токеном
        except TransientError:
            logger.warning("heartbeat failed: coordinator unavailable")
        except CoordinatorError as exc:
            logger.warning("heartbeat failed: %s", exc)
        else:
            state.apply(response)
            if state.paused or state.cancel_requested:
                logger.info(
                    "coordinator command: paused=%s cancel=%s", state.paused, state.cancel_requested
                )
        # Период считается от начала heartbeat: долгий ответ не растягивает интервал
        remaining = max(0.0, client.heartbeat_interval_s - (time.monotonic() - started))
        if await pause(stop, remaining):
            return
