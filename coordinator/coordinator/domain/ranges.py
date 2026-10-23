"""Диапазон id задания: разбор записи `[A,B]`, `A`, `[A,]`, пусто и пары `--from/--to`.

| запись        | смысл                                  |
| ------------- | -------------------------------------- |
| `[A,B]`       | от A до B включительно                 |
| `[A,]`        | от A до бесконечности                  |
| `A`           | то же, что `[A,]`                      |
| пусто / None  | то же, что `[0,]`                      |
| from=A, to=B  | как `[A,B]`; to не задан значит `[A,]` |

Конец диапазона `end=None` значит «бесконечно» (в БД это `jobs.range_end IS NULL`).
"""

import re
from dataclasses import dataclass

# range_chunks.end + 1 (значение next_id у пройденного блока) обязано влезть в bigint
MAX_ID = 2**63 - 2

_BRACKETS = re.compile(r"^\[\s*([0-9]+)\s*,\s*([0-9]*)\s*\]$")
_SINGLE = re.compile(r"^[0-9]+$")


class RangeError(ValueError):
    """Диапазон записан неверно или задан противоречиво: сообщение можно показать пользователю."""


@dataclass(frozen=True)
class IdRange:
    start: int
    end: int | None  # None: бесконечно

    def __post_init__(self) -> None:
        _check_bound("start", self.start)
        if self.end is not None:
            _check_bound("end", self.end)
            if self.end < self.start:
                raise RangeError(f"range end {self.end} is less than start {self.start}")

    @property
    def is_infinite(self) -> bool:
        return self.end is None

    @property
    def size(self) -> int | None:
        """Сколько id в диапазоне; None для бесконечного."""
        return None if self.end is None else self.end - self.start + 1

    def __contains__(self, external_id: object) -> bool:
        if not isinstance(external_id, int) or isinstance(external_id, bool):
            return False
        return external_id >= self.start and (self.end is None or external_id <= self.end)

    def __str__(self) -> str:
        return f"[{self.start},{'' if self.end is None else self.end}]"


def _check_bound(name: str, value: int) -> None:
    if isinstance(value, bool) or not isinstance(value, int):
        raise RangeError(f"range {name} must be an integer")
    if value < 0:
        raise RangeError(f"range {name} must not be negative, got {value}")
    if value > MAX_ID:
        raise RangeError(f"range {name} is too large, the maximum is {MAX_ID}")


def parse_range(text: str | None) -> IdRange:
    """Разбор записи диапазона. Пробелы по краям и внутри скобок допускаются."""
    if text is None or not text.strip():
        return IdRange(0, None)
    value = text.strip()
    if _SINGLE.match(value):
        return IdRange(int(value), None)
    match = _BRACKETS.match(value)
    if match is None:
        raise RangeError(f"cannot parse range {text!r}: use [A,B], [A,], A or leave it empty")
    start, end = match.groups()
    return IdRange(int(start), int(end) if end else None)


def range_from_options(start: int | None, end: int | None) -> IdRange:
    """Диапазон из опций `--from` и `--to`: from по умолчанию 0, to по умолчанию бесконечно."""
    return IdRange(0 if start is None else start, end)
