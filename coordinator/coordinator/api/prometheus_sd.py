"""Список агентов для Prometheus (service discovery по HTTP), этап 13.

На сервере агенты стоят на других машинах, и Prometheus должен знать их адреса. Они берутся из
страницы «Серверы»: у каждого развёрнутого сервера агент отдаёт метрики на порту `METRICS_PORT`
(по умолчанию 9101). Как и `/metrics`, адрес доступен только внутри сети compose: nginx его наружу
не отдаёт (`/internal/` закрыт), порт координатора не опубликован. Секретов в ответе нет.
"""

from typing import Any

from fastapi import APIRouter, Request
from sqlalchemy import select

from coordinator.db.models import Server
from coordinator.domain.enums import ServerStatus

router = APIRouter(tags=["metrics"])

DEFAULT_METRICS_PORT = 9101


def _port(agent_settings: dict[str, Any] | None) -> int:
    raw = (agent_settings or {}).get("METRICS_PORT", DEFAULT_METRICS_PORT)
    try:
        return int(raw)
    except (TypeError, ValueError):
        return DEFAULT_METRICS_PORT


@router.get("/internal/prometheus/agents", include_in_schema=False)
async def prometheus_agents(request: Request) -> list[dict[str, Any]]:
    """Цели для Prometheus: `[{"targets": ["адрес:порт"], "labels": {"worker": "имя"}}]`.

    Берутся развёрнутые серверы. Порт 0 в настройках агента значит «метрики выключены»: такой
    сервер пропускается.
    """
    async with request.app.state.session_factory() as session:
        rows = (
            await session.execute(
                select(Server.name, Server.host, Server.agent_settings)
                .where(Server.status == ServerStatus.DEPLOYED)
                .order_by(Server.name)
            )
        ).all()
    targets: list[dict[str, Any]] = []
    for name, host, settings in rows:
        port = _port(settings)
        if port == 0:
            continue
        address = f"[{host}]" if ":" in host and not host.startswith("[") else host
        targets.append({"targets": [f"{address}:{port}"], "labels": {"worker": name}})
    return targets
