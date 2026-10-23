import pytest
from coordinator.domain.ranges import MAX_ID, IdRange, RangeError, parse_range, range_from_options


@pytest.mark.parametrize(
    ("text", "start", "end"),
    [
        ("[0,1000]", 0, 1000),
        ("[5,5]", 5, 5),
        ("[ 10 , 20 ]", 10, 20),
        ("  [1,2]  ", 1, 2),
        ("[7,]", 7, None),
        ("[ 7 , ]", 7, None),
        ("42", 42, None),
        (" 42 ", 42, None),
        ("0", 0, None),
        ("", 0, None),
        ("   ", 0, None),
        (None, 0, None),
        ("[007,010]", 7, 10),
    ],
)
def test_supported_notations(text: str | None, start: int, end: int | None) -> None:
    assert parse_range(text) == IdRange(start, end)


@pytest.mark.parametrize(
    "text",
    [
        "[,10]",
        "[]",
        "[1,2,3]",
        "[1;2]",
        "(1,2)",
        "[1,2",
        "1,2]",
        "1-2",
        "1..2",
        "a",
        "[a,b]",
        "-5",
        "[-1,5]",
        "[1,-5]",
        "1.5",
        "[1.5,2]",
        "٣",  # арабская цифра: int() её принимает, нам она не нужна
        "[١,٢]",
        "1 2",
    ],
)
def test_malformed_notation_is_rejected(text: str) -> None:
    with pytest.raises(RangeError):
        parse_range(text)


def test_end_before_start_is_rejected() -> None:
    with pytest.raises(RangeError, match="less than start"):
        parse_range("[10,9]")
    with pytest.raises(RangeError):
        range_from_options(10, 9)


def test_bounds_are_limited_to_what_the_database_can_hold() -> None:
    assert parse_range(f"[0,{MAX_ID}]").end == MAX_ID
    for text in (f"[0,{MAX_ID + 1}]", f"{MAX_ID + 1}", "[99999999999999999999,]"):
        with pytest.raises(RangeError, match="too large"):
            parse_range(text)


def test_error_message_names_the_accepted_forms() -> None:
    with pytest.raises(RangeError) as info:
        parse_range("nonsense")
    assert "[A,B]" in str(info.value)


def test_options_from_and_to() -> None:
    assert range_from_options(5, 10) == IdRange(5, 10)
    assert range_from_options(5, None) == IdRange(5, None)
    assert range_from_options(None, 10) == IdRange(0, 10)
    assert range_from_options(None, None) == IdRange(0, None)


@pytest.mark.parametrize(("start", "end"), [(-1, 5), (0, -1)])
def test_options_reject_negative_values(start: int, end: int) -> None:
    with pytest.raises(RangeError, match="negative"):
        range_from_options(start, end)


def test_options_reject_non_integers() -> None:
    with pytest.raises(RangeError, match="integer"):
        range_from_options(True, None)
    with pytest.raises(RangeError, match="integer"):
        range_from_options(1.5, None)  # type: ignore[arg-type]


def test_size_and_infinity() -> None:
    assert IdRange(0, 999).size == 1000
    assert IdRange(5, 5).size == 1
    assert IdRange(0, None).size is None
    assert IdRange(0, None).is_infinite is True
    assert IdRange(0, 0).is_infinite is False


def test_contains() -> None:
    bounded = IdRange(10, 20)
    assert 10 in bounded
    assert 20 in bounded
    assert 9 not in bounded
    assert 21 not in bounded
    infinite = IdRange(10, None)
    assert 10**12 in infinite
    assert 9 not in infinite
    assert True not in bounded  # bool тоже int, но id им быть не может
    assert "15" not in bounded


def test_str_round_trips_through_the_parser() -> None:
    for value in (IdRange(0, 1000), IdRange(7, None), IdRange(3, 3)):
        assert parse_range(str(value)) == value
    assert str(IdRange(0, None)) == "[0,]"
