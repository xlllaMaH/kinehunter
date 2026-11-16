import pytest
from coordinator.domain.rps import split_rps
from hypothesis import given
from hypothesis import strategies as st


def test_the_limit_is_split_in_proportion_to_the_threads() -> None:
    shares = split_rps(30.0, {1: 16, 2: 32, 3: 64})
    assert shares == {
        1: pytest.approx(30 * 16 / 112),
        2: pytest.approx(30 * 32 / 112),
        3: 30 * 64 / 112,
    }
    assert shares[3] == pytest.approx(shares[1] * 4)


def test_a_single_agent_gets_everything() -> None:
    assert split_rps(30.0, {7: 16}) == {7: 30.0}


def test_equal_threads_give_equal_shares() -> None:
    assert split_rps(30.0, {1: 8, 2: 8, 3: 8}) == {1: 10.0, 2: 10.0, 3: 10.0}


def test_when_an_agent_leaves_the_others_get_its_share_in_proportion() -> None:
    before = split_rps(30.0, {1: 16, 2: 32, 3: 64})
    after = split_rps(30.0, {1: 16, 3: 64})
    assert after[1] > before[1]
    assert after[3] > before[3]
    assert after[3] == pytest.approx(after[1] * 4)  # соотношение 1:4 то же, что и было
    assert sum(after.values()) == pytest.approx(30.0)


def test_when_an_agent_joins_the_others_give_up_a_part() -> None:
    before = split_rps(30.0, {1: 16})
    after = split_rps(30.0, {1: 16, 2: 16})
    assert (before[1], after[1]) == (30.0, 15.0)


@pytest.mark.parametrize(
    ("total", "threads"),
    [(0.0, {1: 4}), (-1.0, {1: 4}), (10.0, {}), (10.0, {1: 0}), (10.0, {1: 4, 2: -2})],
)
def test_nonsense_input_is_refused(total: float, threads: dict[int, int]) -> None:
    with pytest.raises(ValueError):
        split_rps(total, threads)


@given(
    total=st.floats(min_value=0.1, max_value=1000, allow_nan=False),
    threads=st.dictionaries(
        st.integers(min_value=1, max_value=10_000),
        st.integers(min_value=1, max_value=1024),
        min_size=1,
        max_size=50,
    ),
)
def test_the_shares_always_add_up_to_the_total_and_follow_the_threads(
    total: float, threads: dict[int, int]
) -> None:
    shares = split_rps(total, threads)
    assert set(shares) == set(threads)
    assert sum(shares.values()) == pytest.approx(total)
    assert all(share > 0 for share in shares.values())
    for a in threads:
        for b in threads:
            if threads[a] >= threads[b]:
                assert shares[a] >= shares[b] - 1e-9
