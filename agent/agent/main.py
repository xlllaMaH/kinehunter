"""Точка входа агента: настройки, логи, корректная остановка по SIGINT и SIGTERM."""

import asyncio
import logging
import signal
import sys
from contextlib import suppress

from pydantic import ValidationError

from agent.config import AgentSettings, load_settings

logger = logging.getLogger("agent")


def configure_logging(level: str) -> None:
    logging.basicConfig(
        level=level,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        stream=sys.stderr,
        force=True,
    )


def install_stop_handlers(stop: asyncio.Event) -> None:
    """SIGINT и SIGTERM переводят агента в остановку: он дорабатывает текущее и выходит."""
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        # Windows не поддерживает add_signal_handler: там остаётся обычный KeyboardInterrupt
        with suppress(NotImplementedError):
            loop.add_signal_handler(sig, stop.set)


async def serve(settings: AgentSettings, stop: asyncio.Event) -> None:
    """Работа агента до сигнала остановки. Циклы регистрации, heartbeat и блоков добавятся здесь."""
    logger.info(
        "agent %s started: coordinator=%s target=%s threads=%d",
        settings.worker_name,
        settings.coordinator_url,
        settings.target_base_url,
        settings.threads,
    )
    settings.storage_path.mkdir(parents=True, exist_ok=True)
    await stop.wait()
    logger.info("agent %s stopped", settings.worker_name)


async def run(settings: AgentSettings) -> None:
    stop = asyncio.Event()
    install_stop_handlers(stop)
    await serve(settings, stop)


def main() -> int:
    try:
        settings = load_settings()
    except ValidationError as exc:
        # Только имена полей и причины: значения (в том числе ключ регистрации) не печатаем
        problems = "; ".join(
            f"{'.'.join(str(p) for p in err['loc'])}: {err['msg']}" for err in exc.errors()
        )
        print(f"agent: invalid configuration: {problems}", file=sys.stderr)  # noqa: T201
        return 2
    configure_logging(settings.log_level)
    with suppress(KeyboardInterrupt):
        asyncio.run(run(settings))
    return 0


if __name__ == "__main__":
    sys.exit(main())
