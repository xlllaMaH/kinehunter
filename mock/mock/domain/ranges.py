"""Разбор заголовка Range (один диапазон байтов, RFC 9110)."""

import re

_RANGE = re.compile(r"bytes=(\d*)-(\d*)", re.ASCII)


class RangeNotSatisfiableError(Exception):
    """Диапазон лежит целиком за пределами файла (ответ 416)."""


def parse_range(header: str | None, size: int) -> tuple[int, int] | None:
    """Возвращает (first, last) включительно или None, если файл надо отдать целиком.

    Заголовок без Range, непонятный и с несколькими диапазонами игнорируется (200 целиком).
    """
    if header is None:
        return None
    match = _RANGE.fullmatch(header.strip())
    if match is None:
        return None
    start_text, end_text = match.groups()
    if not start_text and not end_text:
        return None
    if not start_text:  # bytes=-N: последние N байт
        suffix = int(end_text)
        if suffix == 0:
            raise RangeNotSatisfiableError
        return max(0, size - suffix), size - 1
    start = int(start_text)
    if end_text and int(end_text) < start:
        return None  # некорректный диапазон игнорируется
    if start >= size:
        raise RangeNotSatisfiableError
    end = int(end_text) if end_text else size - 1
    return start, min(end, size - 1)
