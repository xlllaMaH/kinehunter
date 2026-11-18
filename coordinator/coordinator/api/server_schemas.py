"""Схемы API серверов (9.14). Пароля и ключа в ответах нет никогда: они только принимаются."""

import re
from datetime import datetime
from typing import Annotated, Any, Self

from pydantic import Field, SecretStr, field_validator, model_validator
from shared.protocol import MAX_THREADS

from coordinator.api.schemas import ApiModel
from coordinator.domain.enums import ServerAuthType, ServerStatus

_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")
_HOST = re.compile(r"^[A-Za-z0-9]([A-Za-z0-9.:-]{0,253}[A-Za-z0-9])?$|^\[[0-9A-Fa-f:.]+\]$")
_USER = re.compile(r"^[A-Za-z_][A-Za-z0-9_.-]{0,31}$")
MAX_KEY_CHARS = 20_000
MAX_PASSWORD_CHARS = 512

Name = Annotated[str, Field(min_length=1, max_length=100)]


class ServerAccess(ApiModel):
    """Как войти на сервер: пароль или закрытый ключ (с фразой, если она есть)."""

    auth_type: ServerAuthType
    password: SecretStr | None = Field(default=None, max_length=MAX_PASSWORD_CHARS)
    private_key: SecretStr | None = Field(default=None, max_length=MAX_KEY_CHARS)
    passphrase: SecretStr | None = Field(default=None, max_length=MAX_PASSWORD_CHARS)

    @model_validator(mode="after")
    def _matches_auth_type(self) -> Self:
        if self.auth_type is ServerAuthType.PASSWORD:
            if not self.password or not self.password.get_secret_value():
                raise ValueError("password is required for password login")
            if self.private_key or self.passphrase:
                raise ValueError("private_key and passphrase are not used with password login")
        else:
            if not self.private_key or not self.private_key.get_secret_value().strip():
                raise ValueError("private_key is required for key login")
            if self.password:
                raise ValueError("password is not used with key login")
        return self

    def as_secret(self) -> dict[str, Any]:
        """Содержимое для шифрования в БД."""
        if self.auth_type is ServerAuthType.PASSWORD:
            assert self.password is not None
            return {"password": self.password.get_secret_value()}
        assert self.private_key is not None
        secret: dict[str, Any] = {"private_key": self.private_key.get_secret_value().strip() + "\n"}
        if self.passphrase and self.passphrase.get_secret_value():
            secret["passphrase"] = self.passphrase.get_secret_value()
        return secret


class ServerCreateRequest(ServerAccess):
    name: Name
    host: Annotated[str, Field(min_length=1, max_length=255)]
    port: int = Field(default=22, ge=1, le=65535)
    ssh_user: Annotated[str, Field(min_length=1, max_length=32)]
    threads: int = Field(default=16, gt=0, le=MAX_THREADS)
    agent_settings: dict[str, str | int] = Field(default_factory=dict, max_length=20)

    @field_validator("name")
    @classmethod
    def _name(cls, value: str) -> str:
        if not _NAME.match(value):
            raise ValueError("name may contain letters, digits, dot, dash and underscore")
        return value

    @field_validator("host")
    @classmethod
    def _host(cls, value: str) -> str:
        value = value.strip()
        if not _HOST.match(value):
            raise ValueError("host must be a DNS name or an IP address")
        return value

    @field_validator("ssh_user")
    @classmethod
    def _user(cls, value: str) -> str:
        if not _USER.match(value):
            raise ValueError("ssh_user has characters that are not allowed")
        return value


class ServerPatchRequest(ApiModel):
    """Частичное изменение. Имя не меняется (это имя агента). Смена адреса сбрасывает отпечаток."""

    host: Annotated[str, Field(min_length=1, max_length=255)] | None = None
    port: int | None = Field(default=None, ge=1, le=65535)
    ssh_user: Annotated[str, Field(min_length=1, max_length=32)] | None = None
    threads: int | None = Field(default=None, gt=0, le=MAX_THREADS)
    agent_settings: dict[str, str | int] | None = Field(default=None, max_length=20)
    access: ServerAccess | None = None

    @field_validator("host")
    @classmethod
    def _host(cls, value: str | None) -> str | None:
        if value is not None:
            value = value.strip()
            if not _HOST.match(value):
                raise ValueError("host must be a DNS name or an IP address")
        return value

    @field_validator("ssh_user")
    @classmethod
    def _user(cls, value: str | None) -> str | None:
        if value is not None and not _USER.match(value):
            raise ValueError("ssh_user has characters that are not allowed")
        return value


class TrustHostKeyRequest(ApiModel):
    fingerprint: Annotated[str, Field(min_length=10, max_length=100)]


class ServerOut(ApiModel):
    id: int
    name: str
    host: str
    port: int
    ssh_user: str
    auth_type: ServerAuthType
    threads: int
    agent_settings: dict[str, Any]
    status: ServerStatus
    # подтверждённый отпечаток хоста; пока его нет, деплой невозможен
    host_key_fingerprint: str | None
    host_key_confirmed: bool
    # отпечаток, который хост показал в последний раз и который ждёт подтверждения человеком
    pending_fingerprint: str | None
    check_info: dict[str, Any] | None
    checked_at: datetime | None
    agent_version: str | None
    # версия агента, которую умеет ставить этот координатор (для подсказки «обновить»)
    latest_version: str | None
    deployed_at: datetime | None
    deploy_log: list[str]
    last_error: str | None
    worker_id: int | None
    created_at: datetime
    updated_at: datetime
