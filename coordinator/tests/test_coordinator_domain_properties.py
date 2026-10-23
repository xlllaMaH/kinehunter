"""Свойства 3.03–3.05 на случайных данных (hypothesis): диапазоны, нарезка, переходы статусов."""

from itertools import islice

import pytest
from coordinator.domain.chunking import (
    MAX_CHUNK_SIZE,
    chunk_count,
    iter_chunks,
    next_chunks,
    split_range,
)
from coordinator.domain.ranges import MAX_ID, IdRange, RangeError, parse_range, range_from_options
from coordinator.domain.states import CHUNK, DOWNLOAD, ITEM, JOB, WORKER, InvalidTransitionError
from hypothesis import given, settings
from hypothesis import strategies as st

ids = st.integers(min_value=0, max_value=MAX_ID)
chunk_sizes = st.integers(min_value=1, max_value=MAX_CHUNK_SIZE)


@st.composite
def finite_ranges(draw: st.DrawFn, max_len: int = 5000) -> IdRange:
    start = draw(st.integers(min_value=0, max_value=MAX_ID - max_len))
    length = draw(st.integers(min_value=0, max_value=max_len))
    return IdRange(start, start + length)


@st.composite
def any_ranges(draw: st.DrawFn) -> IdRange:
    start = draw(ids)
    if draw(st.booleans()):
        return IdRange(start, None)
    return IdRange(start, draw(st.integers(min_value=start, max_value=MAX_ID)))


# --- ranges ---------------------------------------------------------------------------------


@given(any_ranges())
def test_a_range_survives_printing_and_parsing(id_range: IdRange) -> None:
    assert parse_range(str(id_range)) == id_range


@given(ids)
def test_a_bare_number_means_from_it_to_infinity(start: int) -> None:
    assert parse_range(str(start)) == parse_range(f"[{start},]") == IdRange(start, None)


@given(any_ranges(), st.text(alphabet=" \t", max_size=3), st.text(alphabet=" \t", max_size=3))
def test_spaces_do_not_change_the_meaning(id_range: IdRange, before: str, after: str) -> None:
    end = "" if id_range.end is None else id_range.end
    padded = f"{before}[{before}{id_range.start}{after},{after}{end}{before}]{after}"
    assert parse_range(padded) == id_range


@given(st.text(max_size=40))
def test_arbitrary_text_is_either_a_valid_range_or_a_range_error(text: str) -> None:
    try:
        id_range = parse_range(text)
    except RangeError:
        return
    assert 0 <= id_range.start <= MAX_ID
    assert id_range.end is None or id_range.start <= id_range.end <= MAX_ID


@given(st.one_of(st.none(), ids), st.one_of(st.none(), ids))
def test_options_agree_with_the_bracket_notation(start: int | None, end: int | None) -> None:
    try:
        from_options = range_from_options(start, end)
    except RangeError:
        assert start is not None and end is not None and end < start
        return
    low = 0 if start is None else start
    assert from_options == parse_range(f"[{low},{'' if end is None else end}]")


@given(any_ranges(), ids)
def test_membership_matches_the_bounds(id_range: IdRange, external_id: int) -> None:
    expected = id_range.start <= external_id and (
        id_range.end is None or external_id <= id_range.end
    )
    assert (external_id in id_range) is expected


# --- chunking -------------------------------------------------------------------------------


@given(finite_ranges(), st.integers(min_value=1, max_value=2000))
def test_chunks_cover_the_range_without_gaps_or_overlaps(
    id_range: IdRange, chunk_size: int
) -> None:
    chunks = split_range(id_range, chunk_size)
    assert id_range.end is not None
    assert chunks[0].start == id_range.start
    assert chunks[-1].end == id_range.end
    assert len(chunks) == chunk_count(id_range, chunk_size)
    for left, right in zip(chunks, chunks[1:], strict=False):
        assert left.end + 1 == right.start
    assert all(c.size == chunk_size for c in chunks[:-1])
    assert 1 <= chunks[-1].size <= chunk_size
    assert sum(c.size for c in chunks) == id_range.size


@given(finite_ranges(), st.integers(min_value=1, max_value=2000), st.data())
def test_every_id_belongs_to_exactly_one_chunk(
    id_range: IdRange, chunk_size: int, data: st.DataObject
) -> None:
    assert id_range.end is not None
    probe = data.draw(st.integers(min_value=id_range.start, max_value=id_range.end))
    owners = [c for c in split_range(id_range, chunk_size) if c.start <= probe <= c.end]
    assert len(owners) == 1
    # и номер блока считается арифметикой от начала диапазона, без выравнивания по кратным
    assert owners[0].start == id_range.start + (probe - id_range.start) // chunk_size * chunk_size


@given(
    finite_ranges(), st.integers(min_value=1, max_value=500), st.integers(min_value=1, max_value=7)
)
def test_cutting_in_portions_gives_the_same_chunks_as_cutting_at_once(
    id_range: IdRange, chunk_size: int, portion: int
) -> None:
    expected = split_range(id_range, chunk_size)
    collected = []
    from_id = None
    while True:
        batch = next_chunks(id_range, chunk_size, portion, from_id=from_id)
        if not batch:
            break
        collected.extend(batch)
        from_id = batch[-1].end + 1
    assert collected == expected


@settings(max_examples=100)
@given(ids, chunk_sizes, st.integers(min_value=0, max_value=50))
def test_infinite_range_gives_contiguous_chunks_within_the_limit(
    start: int, chunk_size: int, count: int
) -> None:
    chunks = next_chunks(IdRange(start, None), chunk_size, count)
    assert len(chunks) <= count
    if chunks:
        assert chunks[0].start == start
    for left, right in zip(chunks, chunks[1:], strict=False):
        assert left.end + 1 == right.start
    assert all(c.start <= c.end <= MAX_ID and c.size <= chunk_size for c in chunks)


@given(any_ranges(), chunk_sizes)
def test_iteration_is_lazy_and_ordered_for_any_range(id_range: IdRange, chunk_size: int) -> None:
    head = list(islice(iter_chunks(id_range, chunk_size), 5))
    assert [c.start for c in head] == sorted(c.start for c in head)
    assert all(c.start in id_range and c.end in id_range for c in head)


# --- transitions ----------------------------------------------------------------------------

TABLES = [JOB, CHUNK, ITEM, DOWNLOAD, WORKER]


@given(st.sampled_from(TABLES), st.data())
def test_random_walks_never_leave_the_table(table, data: st.DataObject) -> None:  # type: ignore[no-untyped-def]
    current = data.draw(st.sampled_from(sorted(table.reachable_from(next(iter(table._allowed))))))
    for _ in range(data.draw(st.integers(min_value=0, max_value=30))):
        options = sorted(table.allowed(current))
        if not options:
            assert table.is_terminal(current)
            break
        nxt = data.draw(st.sampled_from(options))
        table.ensure(current, nxt)
        current = nxt


@given(st.sampled_from(TABLES), st.data())
def test_can_and_ensure_always_agree(table, data: st.DataObject) -> None:  # type: ignore[no-untyped-def]
    statuses = sorted(table._allowed)
    current = data.draw(st.sampled_from(statuses))
    new = data.draw(st.sampled_from(statuses))
    if table.can(current, new):
        table.ensure(current, new)
    else:
        with pytest.raises(InvalidTransitionError):
            table.ensure(current, new)
    assert table.can(current, new) == (new in table.allowed(current))
