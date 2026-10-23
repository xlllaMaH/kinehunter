import pytest
from coordinator.domain.chunking import (
    MAX_CHUNK_SIZE,
    MAX_CHUNKS_AT_ONCE,
    ChunkingError,
    ChunkSpec,
    chunk_count,
    iter_chunks,
    next_chunks,
    split_range,
)
from coordinator.domain.ranges import MAX_ID, IdRange


def bounds(chunks: list[ChunkSpec]) -> list[tuple[int, int]]:
    return [(c.start, c.end) for c in chunks]


def test_range_that_divides_evenly() -> None:
    assert bounds(split_range(IdRange(0, 2999), 1000)) == [(0, 999), (1000, 1999), (2000, 2999)]


def test_last_chunk_is_shorter() -> None:
    assert bounds(split_range(IdRange(0, 2500), 1000)) == [(0, 999), (1000, 1999), (2000, 2500)]


def test_chunks_start_at_the_range_start_not_at_a_multiple() -> None:
    chunks = split_range(IdRange(5, 2500), 1000)
    assert bounds(chunks) == [(5, 1004), (1005, 2004), (2005, 2500)]


def test_range_smaller_than_one_chunk() -> None:
    assert bounds(split_range(IdRange(7, 9), 1000)) == [(7, 9)]
    assert bounds(split_range(IdRange(7, 7), 1000)) == [(7, 7)]


def test_chunk_size_one_gives_one_chunk_per_id() -> None:
    assert bounds(split_range(IdRange(3, 5), 1)) == [(3, 3), (4, 4), (5, 5)]


def test_chunks_have_no_gaps_and_no_overlaps() -> None:
    for start, end, size in [
        (0, 0, 1),
        (0, 999, 7),
        (13, 10_000, 333),
        (1, 100, 100),
        (1, 101, 100),
    ]:
        chunks = split_range(IdRange(start, end), size)
        assert chunks[0].start == start
        assert chunks[-1].end == end
        assert all(a.end + 1 == b.start for a, b in zip(chunks, chunks[1:], strict=False))
        assert all(c.size <= size for c in chunks)
        assert all(c.size == size for c in chunks[:-1])
        assert sum(c.size for c in chunks) == end - start + 1


def test_chunk_count_matches_the_split() -> None:
    for start, end, size in [(0, 999, 1000), (0, 1000, 1000), (5, 2500, 1000), (0, 0, 5)]:
        id_range = IdRange(start, end)
        assert chunk_count(id_range, size) == len(split_range(id_range, size))
    assert chunk_count(IdRange(0, None), 1000) is None


def test_infinite_range_is_cut_in_portions() -> None:
    infinite = IdRange(0, None)
    first = next_chunks(infinite, 1000, 3)
    assert bounds(first) == [(0, 999), (1000, 1999), (2000, 2999)]
    # продолжение после уже созданных блоков: с первого id, не вошедшего ни в один блок
    second = next_chunks(infinite, 1000, 2, from_id=first[-1].end + 1)
    assert bounds(second) == [(3000, 3999), (4000, 4999)]


def test_infinite_range_cannot_be_split_at_once() -> None:
    with pytest.raises(ChunkingError, match="next_chunks"):
        split_range(IdRange(0, None), 1000)


def test_finite_range_ends_the_portions() -> None:
    finite = IdRange(0, 2500)
    assert bounds(next_chunks(finite, 1000, 10)) == [(0, 999), (1000, 1999), (2000, 2500)]
    assert next_chunks(finite, 1000, 5, from_id=2501) == []  # диапазон уже нарезан целиком
    assert next_chunks(finite, 1000, 0) == []


def test_from_id_must_lie_inside_the_range() -> None:
    finite = IdRange(10, 99)
    for bad in (9, 101, -1):
        with pytest.raises(ChunkingError, match="outside"):
            next_chunks(finite, 10, 1, from_id=bad)
    assert next_chunks(finite, 10, 1, from_id=100) == []


def test_infinite_range_stops_at_the_database_limit() -> None:
    near_limit = IdRange(MAX_ID - 5, None)
    chunks = list(iter_chunks(near_limit, 4))
    assert bounds(chunks) == [(MAX_ID - 5, MAX_ID - 2), (MAX_ID - 1, MAX_ID)]
    assert chunks[-1].end + 1 <= 2**63 - 1  # next_id пройденного блока влезает в bigint


def test_iteration_is_lazy_for_huge_ranges() -> None:
    chunks = iter_chunks(IdRange(0, 10**15), 1)
    assert next(chunks) == ChunkSpec(0, 0)
    assert next(chunks) == ChunkSpec(1, 1)


def test_too_many_chunks_at_once_is_refused() -> None:
    with pytest.raises(ChunkingError, match="more than"):
        split_range(IdRange(0, MAX_CHUNKS_AT_ONCE * 10), 10)
    assert len(split_range(IdRange(0, MAX_CHUNKS_AT_ONCE * 10 - 1), 10)) == MAX_CHUNKS_AT_ONCE


@pytest.mark.parametrize("size", [0, -1, MAX_CHUNK_SIZE + 1, True, 1.5, "10"])
def test_invalid_chunk_size_is_rejected(size: object) -> None:
    with pytest.raises(ChunkingError, match="chunk_size"):
        split_range(IdRange(0, 10), size)  # type: ignore[arg-type]
    with pytest.raises(ChunkingError, match="chunk_size"):
        next_chunks(IdRange(0, None), size, 1)  # type: ignore[arg-type]


def test_maximum_chunk_size_is_accepted() -> None:
    assert bounds(split_range(IdRange(0, 9), MAX_CHUNK_SIZE)) == [(0, 9)]


@pytest.mark.parametrize("count", [-1, True, 1.5])
def test_invalid_count_is_rejected(count: object) -> None:
    with pytest.raises(ChunkingError, match="count"):
        next_chunks(IdRange(0, None), 10, count)  # type: ignore[arg-type]


def test_chunk_spec_size() -> None:
    assert ChunkSpec(0, 999).size == 1000
    assert ChunkSpec(5, 5).size == 1
