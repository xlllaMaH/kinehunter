import pytest
from coordinator.security import (
    hash_token,
    issue_token,
    secrets_match,
    token_matches,
    worker_id_from_token,
)


def test_a_token_carries_the_worker_id_and_a_random_part() -> None:
    token, token_hash = issue_token(42)
    assert token.startswith("42.")
    assert len(token.split(".", 1)[1]) >= 40  # 32 случайных байта в base64
    assert worker_id_from_token(token) == 42
    assert token_hash == hash_token(token)


def test_tokens_are_unique() -> None:
    assert len({issue_token(1)[0] for _ in range(200)}) == 200


def test_the_database_gets_only_a_hash_of_the_token() -> None:
    token, token_hash = issue_token(7)
    assert token not in token_hash
    assert len(token_hash) == 64 and set(token_hash) <= set("0123456789abcdef")


def test_a_token_matches_only_its_own_hash() -> None:
    token, token_hash = issue_token(5)
    other_token, other_hash = issue_token(5)
    assert token_matches(token, token_hash)
    assert not token_matches(token, other_hash)
    assert not token_matches(other_token, token_hash)
    assert not token_matches(token + "x", token_hash)


def test_no_stored_hash_never_matches() -> None:
    assert not token_matches("5.anything", None)


@pytest.mark.parametrize(
    "token",
    ["", "no-dot", ".rest", "5.", "x.rest", "-5.rest", "5 .rest", "٣.rest", "1e3.rest", "५.rest"],
)
def test_malformed_tokens_have_no_worker_id(token: str) -> None:
    assert worker_id_from_token(token) is None


def test_worker_id_is_taken_from_the_part_before_the_first_dot() -> None:
    assert worker_id_from_token("12.a.b.c") == 12


def test_secrets_compare_equal_and_unequal() -> None:
    assert secrets_match("same", "same")
    assert not secrets_match("same", "other")
    assert not secrets_match("", "x")
    assert not secrets_match("short", "much longer secret")


def test_secrets_with_non_ascii_do_not_raise() -> None:
    assert secrets_match("ключ", "ключ")
    assert not secrets_match("ключ", "key")
