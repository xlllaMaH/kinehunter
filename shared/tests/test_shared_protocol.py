from datetime import UTC, datetime

import pytest
from pydantic import ValidationError
from shared.protocol import (
    ChunkLease,
    Command,
    CompleteRequest,
    DownloadClaimResponse,
    DownloadDoneRequest,
    FailRequest,
    HeartbeatRequest,
    HeartbeatResponse,
    ItemResult,
    LeaseResponse,
    ProgressRequest,
    RegisterRequest,
    ResourceSnapshot,
    clean_line,
    clean_text,
)
from shared.statuses import ItemStatus

KEY = "key-1"
NOW = datetime(2026, 1, 1, tzinfo=UTC)
SHA = "a" * 64


# --- очистка текста -------------------------------------------------------------------------


def test_nul_is_removed_from_text() -> None:
    assert clean_text("after\x00null") == "afternull"
    assert clean_line("after\x00null") == "afternull"


def test_the_mock_tricky_title_is_cleaned() -> None:
    # название из TRICKY_TITLES мока, на котором Postgres падал из-за NUL (найдено в 2.07)
    title = "line1\nline2\r\nline3\x00after-null\x1b[31mred"
    assert clean_line(title) == "line1 line2  line3after-null[31mred"
    assert ItemResult(external_id=1, status=ItemStatus.FOUND, title=title).title == (
        "line1 line2  line3after-null[31mred"
    )


def test_text_keeps_newlines_and_tabs_but_line_does_not() -> None:
    assert clean_text("a\tb\nc\r\nd") == "a\tb\nc\r\nd"
    assert clean_line("a\tb\nc\r\nd") == "a b c  d"


@pytest.mark.parametrize("char", ["\x00", "\x01", "\x08", "\x0b", "\x1b", "\x7f", "\x85", "\x9f"])
def test_control_characters_are_removed(char: str) -> None:
    assert clean_text(f"a{char}b") == "ab"


@pytest.mark.parametrize("char", ["\ud800", "\udbff", "\udc00", "\udfff"])
def test_lone_surrogates_are_removed(char: str) -> None:
    # из них нельзя получить корректный UTF-8: asyncpg отказал бы при записи
    cleaned = clean_text(f"a{char}b")
    assert cleaned == "ab"
    cleaned.encode("utf-8")


def test_ordinary_unicode_is_kept() -> None:
    text = "Урок 1: 日本語のタイトル 🎬 .hidden. "
    assert clean_line(text) == text


def test_cleaning_happens_before_length_checks() -> None:
    assert FailRequest(idempotency_key=KEY, chunk_id=1, reason="x\x00" * 600).reason == "x" * 600
    with pytest.raises(ValidationError):  # после очистки пусто, а reason обязателен
        FailRequest(idempotency_key=KEY, chunk_id=1, reason="\x00\x00")


def test_non_string_values_are_not_swallowed_by_the_cleaner() -> None:
    with pytest.raises(ValidationError):
        ItemResult(external_id=1, status=ItemStatus.FOUND, title=123)  # type: ignore[arg-type]


# --- общие правила --------------------------------------------------------------------------


def test_unknown_fields_are_rejected() -> None:
    with pytest.raises(ValidationError):
        CompleteRequest(idempotency_key=KEY, chunk_id=1, extra=1)  # type: ignore[call-arg]


@pytest.mark.parametrize("key", ["", " ", "a b", "x" * 65, "ключ"])
def test_idempotency_key_must_be_short_and_plain(key: str) -> None:
    with pytest.raises(ValidationError):
        CompleteRequest(idempotency_key=key, chunk_id=1)


def test_idempotency_key_is_required() -> None:
    with pytest.raises(ValidationError):
        CompleteRequest(chunk_id=1)  # type: ignore[call-arg]


# --- register / heartbeat -------------------------------------------------------------------


def test_register_validates_threads_and_name() -> None:
    ok = RegisterRequest(idempotency_key=KEY, name=" worker-01 ", threads=16)
    assert ok.name == " worker-01 "  # пробелы не обрезаем: имя агента сверяется как есть
    for bad in (0, -1, 1025):
        with pytest.raises(ValidationError):
            RegisterRequest(idempotency_key=KEY, name="w", threads=bad)
    with pytest.raises(ValidationError):
        RegisterRequest(idempotency_key=KEY, name="\x00", threads=1)


def test_resources_are_optional_and_non_negative() -> None:
    assert ResourceSnapshot().cpu_percent is None
    assert (
        ResourceSnapshot(cpu_percent=12.5, load_avg=(0.1, 0.2, 0.3), open_files=3).open_files == 3
    )
    with pytest.raises(ValidationError):
        ResourceSnapshot(memory_used=-1)


def test_heartbeat_roundtrip_and_commands() -> None:
    request = HeartbeatRequest(
        idempotency_key=KEY,
        downloads=[{"item_id": 5, "bytes_done": 10}],  # type: ignore[list-item]
    )
    assert request.downloads[0].item_id == 5
    response = HeartbeatResponse.model_validate(
        {"rps_quota": 5, "threads": 16, "commands": ["pause", "cancel"]}
    )
    assert response.commands == [Command.PAUSE, Command.CANCEL]
    with pytest.raises(ValidationError):
        HeartbeatResponse.model_validate({"rps_quota": 5, "threads": 16, "commands": ["reboot"]})
    with pytest.raises(ValidationError):
        HeartbeatResponse.model_validate({"rps_quota": 0, "threads": 16})


# --- lease ----------------------------------------------------------------------------------


def test_lease_response_is_a_chunk_or_a_wait() -> None:
    chunk = ChunkLease(chunk_id=1, start=0, end=999, next_id=0, lease_until=NOW)
    assert LeaseResponse(chunk=chunk).wait_s is None
    assert LeaseResponse(wait_s=5).chunk is None
    with pytest.raises(ValidationError):
        LeaseResponse()
    with pytest.raises(ValidationError):
        LeaseResponse(chunk=chunk, wait_s=5)


@pytest.mark.parametrize(
    ("start", "end", "next_id"),
    [(10, 5, 10), (0, 99, 101), (10, 99, 9), (0, 99, 100)],
)
def test_chunk_lease_checks_the_range(start: int, end: int, next_id: int) -> None:
    kwargs = {"chunk_id": 1, "start": start, "end": end, "next_id": next_id, "lease_until": NOW}
    if next_id == end + 1 and start <= end:  # next_id = end + 1 значит «блок пройден целиком»
        assert ChunkLease(**kwargs).next_id == 100  # type: ignore[arg-type]
    else:
        with pytest.raises(ValidationError):
            ChunkLease(**kwargs)  # type: ignore[arg-type]


def test_lease_until_must_have_a_timezone() -> None:
    with pytest.raises(ValidationError):
        ChunkLease(chunk_id=1, start=0, end=9, next_id=0, lease_until=datetime(2026, 1, 1))


# --- progress -------------------------------------------------------------------------------


def test_progress_accepts_results_and_limits_the_batch() -> None:
    results = [{"external_id": i, "status": "not_found", "http_status": 404} for i in range(500)]
    request = ProgressRequest.model_validate(
        {"idempotency_key": KEY, "chunk_id": 1, "results": results, "next_id": 500}
    )
    assert len(request.results) == 500
    assert request.results[0].status is ItemStatus.NOT_FOUND
    with pytest.raises(ValidationError):
        ProgressRequest.model_validate(
            {"idempotency_key": KEY, "chunk_id": 1, "results": results * 2, "next_id": 1}
        )


@pytest.mark.parametrize("http_status", [99, 600])
def test_item_result_http_status_is_a_real_http_code(http_status: int) -> None:
    with pytest.raises(ValidationError):
        ItemResult(external_id=1, status=ItemStatus.FOUND, http_status=http_status)


def test_item_result_rejects_unknown_status() -> None:
    with pytest.raises(ValidationError):
        ItemResult.model_validate({"external_id": 1, "status": "maybe"})


# --- downloads / fail -----------------------------------------------------------------------


def test_download_claim_response_ties_the_id_to_the_grant() -> None:
    assert DownloadClaimResponse(granted=True, download_id=7).download_id == 7
    assert DownloadClaimResponse(granted=False).download_id is None
    with pytest.raises(ValidationError):
        DownloadClaimResponse(granted=True)
    with pytest.raises(ValidationError):
        DownloadClaimResponse(granted=False, download_id=7)


@pytest.mark.parametrize("sha", ["", "A" * 64, "a" * 63, "g" * 64])
def test_download_done_needs_a_lowercase_hex_sha256(sha: str) -> None:
    with pytest.raises(ValidationError):
        DownloadDoneRequest(idempotency_key=KEY, download_id=1, path="a/b.mp4", size=1, sha256=sha)


def test_download_done_cleans_the_path_and_accepts_a_valid_one() -> None:
    done = DownloadDoneRequest(
        idempotency_key=KEY, download_id=1, path="a/b\x00.mp4", size=0, sha256=SHA
    )
    assert done.path == "a/b.mp4"
