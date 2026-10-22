import pytest
from mock.catalog import resolve
from mock.config import Settings


def make_settings(**overrides: float) -> Settings:
    return Settings(**overrides)  # type: ignore[arg-type]


def test_resolve_is_deterministic() -> None:
    settings = make_settings()
    assert resolve(123, settings) == resolve(123, settings)


def test_seed_changes_the_catalog() -> None:
    a, b = make_settings(seed=1, found_ratio=0.5), make_settings(seed=2, found_ratio=0.5)
    assert [resolve(i, a).found for i in range(200)] != [resolve(i, b).found for i in range(200)]


def test_size_is_within_range() -> None:
    settings = make_settings(min_size=1000, max_size=2000, found_ratio=1)
    sizes = [resolve(i, settings).size for i in range(1000)]
    assert min(sizes) >= 1000
    assert max(sizes) <= 2000
    assert len(set(sizes)) > 100


def test_found_share_matches_ratio() -> None:
    settings = make_settings(found_ratio=0.05)
    total = 20000
    found = sum(resolve(i, settings).found for i in range(total))
    assert abs(found / total - 0.05) < 0.01


def test_ratio_extremes() -> None:
    assert not any(resolve(i, make_settings(found_ratio=0)).found for i in range(500))
    assert all(resolve(i, make_settings(found_ratio=1)).found for i in range(500))


def test_negative_id_is_rejected() -> None:
    with pytest.raises(ValueError):
        resolve(-1, make_settings())
