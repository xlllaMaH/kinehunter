import re

import pytest
from hypothesis import given
from hypothesis import strategies as st
from mock.domain.ids import (
    MAX_VIDEO_ID,
    SLUG_PATTERN,
    UUID_PATTERN,
    id_from_slug,
    id_from_uuid,
    slug_for,
    uuid_for,
)

video_ids = st.integers(min_value=0, max_value=MAX_VIDEO_ID)
BASE58 = re.compile(r"[1-9A-HJ-NP-Za-km-z]{22}")


def test_the_slug_looks_like_a_kinescope_one() -> None:
    slug = slug_for(42, 200810246)
    assert len(slug) == 22
    assert BASE58.fullmatch(slug) and SLUG_PATTERN.fullmatch(slug)
    assert not set(slug) & set("0OIl")  # base58 без похожих символов


def test_the_uuid_has_the_standard_shape() -> None:
    value = uuid_for(42, 200810246)
    assert UUID_PATTERN.fullmatch(value)
    assert value == value.lower()


def test_both_are_deterministic() -> None:
    assert slug_for(42, 7) == slug_for(42, 7)
    assert uuid_for(42, 7) == uuid_for(42, 7)


def test_seed_and_id_change_the_result() -> None:
    assert slug_for(1, 7) != slug_for(2, 7)
    assert slug_for(1, 7) != slug_for(1, 8)
    assert uuid_for(1, 7) != uuid_for(2, 7)
    assert uuid_for(1, 7) != uuid_for(1, 8)


def test_the_slug_and_the_uuid_of_one_id_are_unrelated_strings() -> None:
    assert slug_for(42, 7) != uuid_for(42, 7)
    # разные префиксы: slug нельзя прочитать как uuid и наоборот
    assert id_from_uuid(42, uuid_for(42, 7)) == 7
    assert id_from_slug(42, slug_for(42, 7)) == 7


@given(st.integers(min_value=0, max_value=10**6), video_ids)
def test_a_slug_round_trips(seed: int, video_id: int) -> None:
    assert id_from_slug(seed, slug_for(seed, video_id)) == video_id


@given(st.integers(min_value=0, max_value=10**6), video_ids)
def test_a_uuid_round_trips(seed: int, video_id: int) -> None:
    assert id_from_uuid(seed, uuid_for(seed, video_id)) == video_id


@given(video_ids, video_ids)
def test_different_ids_give_different_slugs_and_uuids(a: int, b: int) -> None:
    if a != b:
        assert slug_for(42, a) != slug_for(42, b)
        assert uuid_for(42, a) != uuid_for(42, b)


def test_the_edges_of_the_id_range() -> None:
    for video_id in (0, 1, MAX_VIDEO_ID):
        assert id_from_slug(42, slug_for(42, video_id)) == video_id
        assert id_from_uuid(42, uuid_for(42, video_id)) == video_id


@pytest.mark.parametrize("video_id", [-1, MAX_VIDEO_ID + 1])
def test_ids_out_of_range_are_rejected(video_id: int) -> None:
    with pytest.raises(ValueError):
        slug_for(42, video_id)
    with pytest.raises(ValueError):
        uuid_for(42, video_id)


def test_a_slug_or_uuid_of_another_seed_is_not_recognised() -> None:
    assert id_from_slug(2, slug_for(1, 7)) is None
    assert id_from_uuid(2, uuid_for(1, 7)) is None


@pytest.mark.parametrize(
    "text",
    ["", "short", "1" * 21, "1" * 23, "0" * 22, "O" * 22, "l" * 22, "!" * 22, "ключ" * 6, "z" * 22],
)
def test_foreign_slugs_are_not_recognised(text: str) -> None:
    assert id_from_slug(42, text) is None


@pytest.mark.parametrize(
    "text",
    [
        "",
        "not-a-uuid",
        "4a8bf906-3e20-4e1c-8d38-a046f89c1169",
        "4A8BF906-3E20-4E1C-8D38-A046F89C1169",
        "4a8bf9063e204e1c8d38a046f89c1169",
        "00000000-0000-0000-0000-000000000000",
    ],
)
def test_foreign_uuids_are_not_recognised(text: str) -> None:
    assert id_from_uuid(42, text) is None


@given(st.text(max_size=40))
def test_arbitrary_text_never_raises_and_never_invents_an_id(text: str) -> None:
    for found, make in ((id_from_slug(42, text), slug_for), (id_from_uuid(42, text), uuid_for)):
        assert (
            found is None or make(42, found) == text
        )  # если распознан, то это в точности наш адрес
