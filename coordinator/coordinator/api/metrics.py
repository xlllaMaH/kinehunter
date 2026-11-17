"""`GET /metrics` для Prometheus (8.01).

Без входа: адрес доступен только внутри сети compose. Прокси (nginx) его наружу не отдаёт,
порт координатора не опубликован. Значений секретов в метриках нет: только счётчики и имена.
"""

from fastapi import APIRouter, Request, Response
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest

from coordinator.prom import PROCESS_REGISTRY, collect_scrape_registry

router = APIRouter(tags=["metrics"])


@router.get("/metrics", include_in_schema=False)
async def metrics(request: Request) -> Response:
    async with request.app.state.session_factory() as session:
        registry = await collect_scrape_registry(session, request.app.state.redis)
    body = generate_latest(PROCESS_REGISTRY) + generate_latest(registry)
    return Response(content=body, media_type=CONTENT_TYPE_LATEST)
