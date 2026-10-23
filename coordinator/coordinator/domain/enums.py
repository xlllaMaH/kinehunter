"""Перечисления координатора, не нужные агентам (поэтому не в shared). Без зависимостей от БД."""

from enum import StrEnum


class RoleName(StrEnum):
    VIEWER = "viewer"  # смотрит
    OPERATOR = "operator"  # управляет заданиями
    ADMIN = "admin"  # всё, включая агентов, токены и терминал


class EventLevel(StrEnum):
    DEBUG = "debug"
    INFO = "info"
    WARNING = "warning"
    ERROR = "error"


class OperationResult(StrEnum):
    SUCCESS = "success"
    FAILURE = "failure"
    DENIED = "denied"  # отказ по правам
