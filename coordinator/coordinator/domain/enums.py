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


class ServerAuthType(StrEnum):
    KEY = "key"  # закрытый SSH-ключ (с парольной фразой или без)
    PASSWORD = "password"  # пароль пользователя


class ServerStatus(StrEnum):
    NEW = "new"  # добавлен, ещё не проверялся
    CHECKED = "checked"  # соединение и требования проверены, агента нет
    DEPLOYING = "deploying"  # идёт деплой
    DEPLOYED = "deployed"  # агент установлен и зарегистрировался
    FAILED = "failed"  # проверка или деплой закончились ошибкой (см. last_error)
