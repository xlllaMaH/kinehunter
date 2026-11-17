"""Схема лимитов и стоп-условий задания (`jobs.limits`, JSONB). Проверяется Pydantic-моделью.

Пустое значение (None) значит «не ограничено». Индивидуальные потоки агента для задания
(`job_workers.threads`) важнее глобальных (`limits.threads`), а те важнее собственных потоков
агента (`workers.threads`).
"""

from typing import Any

from pydantic import BaseModel, ConfigDict, Field
from shared.config import HARD_MAX_RPS
from shared.protocol import MAX_THREADS


class JobLimits(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # Потолок общего RPS задания; зашитый потолок HARD_MAX_RPS всё равно выше
    rps: float | None = Field(default=None, gt=0, le=HARD_MAX_RPS)
    # Потоки каждого агента в этом задании, если для агента не заданы свои
    threads: int | None = Field(default=None, gt=0, le=MAX_THREADS)
    # Стоп-условия (6.08), по умолчанию выключены
    max_runtime_s: int | None = Field(default=None, gt=0)
    max_ids: int | None = Field(default=None, gt=0)
    max_missing_in_a_row: int | None = Field(default=None, gt=0)

    def to_json(self) -> dict[str, Any]:
        return self.model_dump(exclude_none=True)

    @classmethod
    def from_json(cls, raw: dict[str, Any] | None) -> "JobLimits":
        return cls.model_validate(raw or {})
