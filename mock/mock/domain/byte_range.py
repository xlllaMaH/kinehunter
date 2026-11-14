"""Разбор заголовка `Range: bytes=...` для одного диапазона (RFC 9110, раздел 14)."""

import re
from enum import Enum

_RANGE = re.compile(r"bytes=(?P<first>\d*)-(?P<last>\d*)", re.ASCII)


class Unsatisfiable(Enum):
    """Диапазон разобран, но целиком за пределами файла: ответ 416."""

    VALUE = "unsatisfiable"


UNSATISFIABLE = Unsatisfiable.VALUE


def parse_byte_range(header: str, size: int) -> tuple[int, int] | Unsatisfiable | None:
    """(первый, последний байт включительно), UNSATISFIABLE или None, если Range надо игнорировать.

    Игнорируем то, что не понимаем (чужие единицы, несколько диапазонов, мусор): по RFC сервер
    вправе тогда отдать файл целиком и ответить 200.
    """
    match = _RANGE.fullmatch(header.strip())
    if match is None:
        return None
    first, last = match["first"], match["last"]
    if not first and not last:
        return None
    if not first:  # «последние N байт»
        suffix = int(last)
        if suffix == 0:
            return UNSATISFIABLE
        return max(size - suffix, 0), size - 1
    start = int(first)
    end = int(last) if last else size - 1
    if last and end < start:
        return None  # перевёрнутый диапазон по RFC недопустим: игнорируем заголовок
    if start >= size:
        return UNSATISFIABLE
    return start, min(end, size - 1)
