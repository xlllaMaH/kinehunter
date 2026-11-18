from functools import lru_cache
from typing import Self

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Настройки мока из переменных окружения с префиксом MOCK_."""

    model_config = SettingsConfigDict(env_prefix="MOCK_")

    seed: int = 42
    found_ratio: float = Field(default=0.05, ge=0, le=1)
    min_size: int = Field(default=64 * 1024, gt=0)
    max_size: int = Field(default=2 * 1024 * 1024, gt=0)
    # Доля найденных видео, которые отдаются настоящим mp4-роликом (его можно играть в браузере).
    # По умолчанию 0: файл это случайные байты; стенд включает долю для страницы «Загрузки».
    real_clip_ratio: float = Field(default=0.0, ge=0, le=1)
    # HLS: размер сегмента в байтах и длительность, которую заявляет плейлист
    segment_bytes: int = Field(default=256 * 1024, gt=0)
    segment_seconds: float = Field(default=4.0, gt=0)

    @model_validator(mode="after")
    def _check_size_range(self) -> Self:
        if self.min_size > self.max_size:
            raise ValueError("min_size must not exceed max_size")
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()
