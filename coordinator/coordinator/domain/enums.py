"""Перечисления координатора, не нужные агентам (поэтому не в shared). Без зависимостей от БД."""

from enum import StrEnum


class RoleName(StrEnum):
    VIEWER = "viewer"
    OPERATOR = "operator"
    ADMIN = "admin"


class EventLevel(StrEnum):
    DEBUG = "debug"
    INFO = "info"
    WARNING = "warning"
    ERROR = "error"


class OperationResult(StrEnum):
    SUCCESS = "success"
    FAILURE = "failure"
    DENIED = "denied"


class ServerAuthType(StrEnum):
    KEY = "key"
    PASSWORD = "password"


class ServerStatus(StrEnum):
    NEW = "new"
    CHECKED = "checked"
    DEPLOYING = "deploying"
    DEPLOYED = "deployed"
    FAILED = "failed"
