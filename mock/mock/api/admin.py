"""Служебные ручки мока: статистика запросов, эталоны и сброс состояния."""

from typing import Annotated

from fastapi import APIRouter, Depends
from pydantic import BaseModel, field_validator

from mock.config import Settings, get_settings
from mock.domain.catalog import Outcome, resolve
from mock.domain.content import expected_sha256
from mock.domain.hls import segment_count
from mock.domain.ids import slug_for, uuid_for
from mock.middleware.chaos import CHAOS, SCENARIOS, Scenario
from mock.middleware.stats import STATS

router = APIRouter(prefix="/_admin")


@router.get("/stats")
async def stats() -> dict[str, object]:
    return STATS.snapshot()


@router.post("/reset")
async def reset() -> dict[str, str]:
    """Сбросить накопленное состояние: статистику запросов и настройки сбоев."""
    STATS.reset()
    CHAOS.reset()
    return {"status": "ok"}


class ScenarioRequest(BaseModel):
    scenario: Scenario

    @field_validator("scenario")
    @classmethod
    def _only_presets(cls, value: Scenario) -> Scenario:
        if value not in SCENARIOS:
            raise ValueError(f"{value.value} is not a preset, use one of the named scenarios")
        return value


def _scenario_state() -> dict[str, object]:
    return {"scenario": CHAOS.scenario, "config": CHAOS.config.model_dump(mode="json")}


@router.get("/scenario")
async def get_scenario() -> dict[str, object]:
    """Какой сценарий сбоев включён и с какими настройками."""
    return _scenario_state()


@router.put("/scenario")
async def put_scenario(body: ScenarioRequest) -> dict[str, object]:
    """Включить сценарий сбоев: normal, rate_limit_storm, flaky_5xx, slow_network."""
    CHAOS.apply(body.scenario)
    return _scenario_state()


@router.get("/expected/{video_id}")
async def expected(
    video_id: int, settings: Annotated[Settings, Depends(get_settings)]
) -> dict[str, object]:
    """Эталон для проверки загрузки: исход, название, размер, sha256, адреса и число сегментов."""
    entry = resolve(video_id, settings)
    has_file = entry.outcome is Outcome.FOUND
    return {
        "id": video_id,
        "outcome": entry.outcome,
        "title": entry.title,
        "slug": slug_for(settings.seed, video_id),
        "uuid": uuid_for(settings.seed, video_id),
        "size": entry.size if has_file else None,
        "sha256": expected_sha256(settings.seed, video_id, entry.size, entry.clip)
        if has_file
        else None,
        "real_clip": entry.clip is not None,
        "segments": segment_count(entry.size, settings.segment_bytes) if has_file else None,
    }
