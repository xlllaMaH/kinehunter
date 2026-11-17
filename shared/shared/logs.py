"""Структурные JSON-логи и маскирование секретов (6.22).

Одна настройка на координатор и агента: каждая строка лога это JSON с временем (UTC), уровнем,
именем логгера и сообщением; поля ТЗ (job_id, worker_id, chunk_id, external_id, operation, result,
error_code) добавляются, когда о них знает вызывающий код. Всё, что похоже на секрет, заменяется
на `***` ещё до вывода: и значения известных секретов, и поля с «опасными» именами, и строки
вида `Bearer …`, JWT, токен агента и пароль в адресе подключения.

Правило проекта: секреты не попадают в логи. Этот модуль страхует от случайной ошибки, но
писать секреты в сообщения всё равно не нужно.
"""

import logging
import re
import sys
from collections.abc import Iterable, Mapping, MutableMapping
from typing import Any

import structlog

MASK = "***"

# Поле с таким фрагментом в имени считается секретным целиком
_SECRET_KEY_PARTS = (
    "password",
    "passwd",
    "secret",
    "token",
    "authorization",
    "cookie",
    "api_key",
    "apikey",
    "csrf",
    "jwt",
    "enrollment",
    "credential",
    "private_key",
)
# Шаблоны секретов внутри обычного текста
_TEXT_PATTERNS = (
    # заголовок Authorization и cookie с токеном
    (re.compile(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/=-]{6,}"), r"\1 " + MASK),
    # JWT: три base64url-части, первая начинается с eyJ
    (re.compile(r"\beyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]*"), MASK),
    # токен агента: номер.случайная часть
    (re.compile(r"\b\d+\.[A-Za-z0-9_-]{32,}\b"), MASK),
    # пароль в адресе подключения: scheme://user:пароль@host
    (re.compile(r"(?i)\b([a-z][a-z0-9+.-]*://[^\s:/@]*):[^\s@/]+@"), r"\1:" + MASK + "@"),
    # значение в кавычках целиком, даже с пробелами: 'password': 'a b c' и "token": "..."
    (
        re.compile(
            r"(?i)\b([\w-]*(?:password|passwd|secret|token|api[_-]?key|csrf|jwt|credential"
            r"|enrollment|authorization)[\w-]*['\"]?\s*[:=]\s*)(['\"])(.*?)\2"
        ),
        r"\1\2" + MASK + r"\2",
    ),
    # key=value и "key": "value" с секретным именем
    (
        re.compile(
            r"(?i)\b([\w-]*(?:password|passwd|secret|token|api[_-]?key|csrf|jwt|credential|enrollment|authorization)[\w-]*)"
            r"(\"?\s*[:=]\s*\"?)[^\s\",;&}]+"
        ),
        r"\1\2" + MASK,
    ),
)

# Известные значения секретов (из настроек): заменяются где бы ни встретились
_known_secrets: set[str] = set()
_MIN_SECRET_LENGTH = 6


def register_secret(value: str | None) -> None:
    """Запоминает значение секрета: дальше оно маскируется в любом месте любого лога."""
    if value and len(value) >= _MIN_SECRET_LENGTH:
        _known_secrets.add(value)


def register_secrets(values: Iterable[str | None]) -> None:
    for value in values:
        register_secret(value)


def clear_secrets() -> None:
    _known_secrets.clear()


def is_secret_key(key: object) -> bool:
    name = str(key).lower()
    return any(part in name for part in _SECRET_KEY_PARTS)


def mask_text(text: str) -> str:
    # длинные секреты первыми: короткий не должен оставить хвост от длинного
    for secret in sorted(_known_secrets, key=len, reverse=True):
        text = text.replace(secret, MASK)
    for pattern, replacement in _TEXT_PATTERNS:
        text = pattern.sub(replacement, text)
    return text


def mask_value(value: Any, *, _depth: int = 0) -> Any:
    """Маскирует секреты внутри значения: строки, словари, списки. Глубина ограничена."""
    if _depth > 8:
        return MASK
    if isinstance(value, str):
        return mask_text(value)
    if isinstance(value, Mapping):
        return {
            k: MASK if is_secret_key(k) else mask_value(v, _depth=_depth + 1)
            for k, v in value.items()
        }
    if isinstance(value, list | tuple | set | frozenset):
        return [mask_value(v, _depth=_depth + 1) for v in value]
    if isinstance(value, bytes | bytearray):
        return mask_text(bytes(value).decode("utf-8", "replace"))
    return value


def mask_processor(
    _: Any, __: str, event_dict: MutableMapping[str, Any]
) -> MutableMapping[str, Any]:
    """Процессор structlog: последняя защита перед выводом."""
    return {k: MASK if is_secret_key(k) else mask_value(v) for k, v in event_dict.items()}


class MaskingFilter(logging.Filter):
    """Фильтр стандартного logging: сообщение и аргументы записи очищаются от секретов.

    Нужен там, где пишет не structlog (uvicorn, httpx, SQLAlchemy): запись превращается в
    готовую строку без аргументов. Трассировка исключения очищается позже, в форматтере.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, Mapping):
            return True  # запись structlog: словарь уже очищен процессором mask_processor
        record.msg = mask_text(record.getMessage())
        record.args = ()
        return True


def _shared_processors() -> list[Any]:
    return [
        structlog.contextvars.merge_contextvars,
        structlog.stdlib.add_log_level,
        structlog.stdlib.add_logger_name,
        structlog.processors.TimeStamper(fmt="iso", utc=True, key="time"),
    ]


def configure_logging(*, service: str, level: str = "INFO", json_output: bool = True) -> None:
    """Включает JSON-логи для structlog и для стандартного logging (в stderr).

    Повторный вызов безопасен: прежние обработчики корневого логгера заменяются.
    """
    renderer: Any = (
        structlog.processors.JSONRenderer(ensure_ascii=False)
        if json_output
        else structlog.dev.ConsoleRenderer(colors=False)
    )
    pre_chain = _shared_processors()
    structlog.configure(
        processors=[
            *pre_chain,
            structlog.stdlib.PositionalArgumentsFormatter(),
            structlog.processors.format_exc_info,
            mask_processor,
            structlog.stdlib.ProcessorFormatter.wrap_for_formatter,
        ],
        logger_factory=structlog.stdlib.LoggerFactory(),
        wrapper_class=structlog.stdlib.BoundLogger,
        cache_logger_on_first_use=True,
    )
    formatter = structlog.stdlib.ProcessorFormatter(
        foreign_pre_chain=pre_chain,
        processors=[
            structlog.stdlib.ProcessorFormatter.remove_processors_meta,
            structlog.processors.format_exc_info,
            mask_processor,
            renderer,
        ],
    )
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(formatter)
    handler.addFilter(MaskingFilter())

    root = logging.getLogger()
    for old in list(root.handlers):
        root.removeHandler(old)
    root.addHandler(handler)
    root.setLevel(level)
    # uvicorn ставит свои обработчики и не передаёт записи выше: подключаем их к нашему
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        named = logging.getLogger(name)
        named.handlers = [handler]
        named.propagate = False
    # httpx на INFO печатает каждый запрос целиком с адресом: шум и риск утечки
    logging.getLogger("httpx").setLevel(logging.WARNING)
    structlog.contextvars.clear_contextvars()
    structlog.contextvars.bind_contextvars(service=service)


def get_logger(name: str) -> Any:
    """Логгер structlog: `log.info("chunk_done", job_id=1, chunk_id=5, result="success")`."""
    return structlog.get_logger(name)
