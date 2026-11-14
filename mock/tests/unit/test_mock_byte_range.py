import pytest
from mock.domain.byte_range import UNSATISFIABLE, parse_byte_range


@pytest.mark.parametrize(
    ("header", "expected"),
    [
        ("bytes=0-9", (0, 9)),
        ("bytes=5-5", (5, 5)),
        ("bytes=10-", (10, 99)),  # открытый конец: до последнего байта
        ("bytes=90-500", (90, 99)),  # конец за файлом обрезается по размеру
        ("bytes=-10", (90, 99)),  # последние 10 байт
        ("bytes=-500", (0, 99)),  # суффикс длиннее файла: весь файл
        ("  bytes=0-0 ", (0, 0)),
    ],
)
def test_a_single_range_gives_inclusive_bounds(header: str, expected: tuple[int, int]) -> None:
    assert parse_byte_range(header, 100) == expected


@pytest.mark.parametrize("header", ["bytes=100-", "bytes=100-200", "bytes=500-", "bytes=-0"])
def test_a_range_outside_the_file_is_unsatisfiable(header: str) -> None:
    assert parse_byte_range(header, 100) is UNSATISFIABLE


@pytest.mark.parametrize(
    "header",
    ["", "bytes=", "bytes=-", "items=0-5", "bytes=0-5,10-20", "bytes=9-3", "bytes=a-b", "0-5"],
)
def test_what_we_do_not_understand_is_ignored(header: str) -> None:
    assert parse_byte_range(header, 100) is None
