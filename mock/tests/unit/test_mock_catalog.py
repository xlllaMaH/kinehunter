from collections import Counter

import pytest
from mock.config import Settings
from mock.domain.catalog import TRICKY_TITLE_RATIO, TRICKY_TITLES, Outcome, resolve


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


def test_outcome_distribution() -> None:
    settings = make_settings(found_ratio=0.05)
    total = 100_000
    counts = Counter(resolve(i, settings).outcome for i in range(total))
    expected = {
        Outcome.FOUND: (0.05, 0.005),
        Outcome.FORBIDDEN: (0.005, 0.0015),
        Outcome.UNAUTHORIZED: (0.002, 0.001),
        Outcome.NO_DOWNLOAD: (0.01, 0.002),
        Outcome.NOT_FOUND: (0.933, 0.01),
    }
    for outcome, (ratio, tolerance) in expected.items():
        assert abs(counts[outcome] / total - ratio) < tolerance, outcome


def test_found_is_true_only_for_found_outcome() -> None:
    settings = make_settings(found_ratio=0.3)
    for i in range(2000):
        entry = resolve(i, settings)
        assert entry.found == (entry.outcome is Outcome.FOUND)


def test_tricky_titles_cover_all_risky_categories() -> None:
    titles = TRICKY_TITLES
    assert any("../" in t for t in titles)
    assert any("..\\" in t for t in titles)
    assert any(any(ord(c) < 32 for c in t) for t in titles)
    assert any(len(t) > 300 for t in titles)
    assert any(not t.isascii() for t in titles)
    assert any("<" in t and '"' in t for t in titles)


def test_titles_are_deterministic_and_never_empty() -> None:
    settings = make_settings()
    for i in range(1000):
        title = resolve(i, settings).title
        assert title
        assert title == resolve(i, settings).title


def test_share_of_tricky_titles_is_about_twenty_percent() -> None:
    settings = make_settings()
    total = 20_000
    tricky = sum(resolve(i, settings).title in TRICKY_TITLES for i in range(total))
    assert abs(tricky / total - TRICKY_TITLE_RATIO) < 0.02


def test_every_tricky_title_is_used() -> None:
    settings = make_settings()
    used = {resolve(i, settings).title for i in range(5000)}
    assert set(TRICKY_TITLES) <= used
