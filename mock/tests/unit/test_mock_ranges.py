import pytest
from mock.domain.ranges import RangeNotSatisfiableError, parse_range


@pytest.mark.parametrize(
    ("header", "expected"),
    [
        ("bytes=0-99", (0, 99)),
        ("bytes=100-", (100, 999)),
        ("bytes=-50", (950, 999)),
        ("bytes=-5000", (0, 999)),  # суффикс больше файла: весь файл
        ("bytes=900-5000", (900, 999)),  # конец за пределами: обрезается
        ("bytes=0-0", (0, 0)),
        ("bytes=999-999", (999, 999)),
        (" bytes=10-20 ", (10, 20)),
    ],
)
def test_valid_ranges(header: str, expected: tuple[int, int]) -> None:
    assert parse_range(header, 1000) == expected


@pytest.mark.parametrize(
    "header",
    [
        None,
        "",
        "bytes=",
        "bytes=-",
        "bytes=abc-def",
        "items=0-10",
        "bytes=0-1,5-6",  # несколько диапазонов: игнорируем
        "bytes=20-10",  # конец раньше начала: игнорируем
        "bytes=1_0-20",
        "bytes=+5-10",
    ],
)
def test_ignored_ranges_mean_full_file(header: str | None) -> None:
    assert parse_range(header, 1000) is None


@pytest.mark.parametrize("header", ["bytes=1000-", "bytes=2000-3000", "bytes=-0"])
def test_unsatisfiable_ranges(header: str) -> None:
    with pytest.raises(RangeNotSatisfiableError):
        parse_range(header, 1000)
