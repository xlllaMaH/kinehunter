import hashlib

import pytest
from mock.domain.content import BLOCK_SIZE, expected_sha256, iter_content, read_range


def full(seed: int, video_id: int, size: int) -> bytes:
    return b"".join(iter_content(seed, video_id, size))


def test_total_length_matches_size() -> None:
    assert len(full(1, 10, 100_000)) == 100_000
    assert len(full(1, 10, 1)) == 1


def test_content_is_deterministic() -> None:
    assert full(1, 10, 5000) == full(1, 10, 5000)


def test_different_id_or_seed_gives_different_bytes() -> None:
    assert full(1, 10, 5000) != full(1, 11, 5000)
    assert full(1, 10, 5000) != full(2, 10, 5000)


@pytest.mark.parametrize(
    ("offset", "length"),
    [(0, 1), (0, BLOCK_SIZE), (5, 100), (BLOCK_SIZE - 1, 2), (999, 1), (123, 4000)],
)
def test_range_matches_slice_of_full_file(offset: int, length: int) -> None:
    whole = full(3, 42, 5000)
    assert read_range(3, 42, offset, length) == whole[offset : offset + length]


def test_iter_content_with_offset_and_length() -> None:
    whole = full(3, 42, 5000)
    part = b"".join(iter_content(3, 42, 5000, offset=700, length=1234, chunk_size=100))
    assert part == whole[700:1934]


def test_length_is_clamped_to_file_size() -> None:
    whole = full(3, 42, 1000)
    part = b"".join(iter_content(3, 42, 1000, offset=900, length=5000))
    assert part == whole[900:]


def test_chunk_size_does_not_change_bytes() -> None:
    assert b"".join(iter_content(3, 42, 5000, chunk_size=7)) == full(3, 42, 5000)


def test_negative_arguments_are_rejected() -> None:
    with pytest.raises(ValueError):
        read_range(1, 1, -1, 10)


def test_expected_sha256_matches_hash_of_full_file() -> None:
    assert expected_sha256(3, 42, 5000) == hashlib.sha256(full(3, 42, 5000)).hexdigest()


def test_expected_sha256_is_cached() -> None:
    expected_sha256.cache_clear()
    first = expected_sha256(3, 43, 100_000)
    hits_before = expected_sha256.cache_info().hits
    assert expected_sha256(3, 43, 100_000) == first
    assert expected_sha256.cache_info().hits == hits_before + 1


def test_expected_sha256_differs_for_id_seed_and_size() -> None:
    base = expected_sha256(3, 42, 5000)
    assert expected_sha256(3, 43, 5000) != base
    assert expected_sha256(4, 42, 5000) != base
    assert expected_sha256(3, 42, 5001) != base
