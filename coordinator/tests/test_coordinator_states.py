from enum import StrEnum

import pytest
from coordinator.domain.states import (
    CHUNK,
    DOWNLOAD,
    ITEM,
    JOB,
    WORKER,
    InvalidTransitionError,
    TransitionTable,
)
from shared.statuses import ChunkStatus, DownloadStatus, ItemStatus, JobStatus, WorkerStatus

JS, CS, IS, DS, WS = JobStatus, ChunkStatus, ItemStatus, DownloadStatus, WorkerStatus

TABLES = [
    (JOB, JobStatus, JS.CREATED),
    (CHUNK, ChunkStatus, CS.PENDING),
    (ITEM, ItemStatus, IS.PENDING),
    (DOWNLOAD, DownloadStatus, DS.DOWNLOADING),
    (WORKER, WorkerStatus, WS.OFFLINE),
]


@pytest.mark.parametrize(("table", "status_type", "initial"), TABLES)
def test_every_status_has_a_row_and_no_self_transitions(
    table: TransitionTable, status_type: type[StrEnum], initial: StrEnum
) -> None:
    for status in status_type:
        assert status not in table.allowed(status)
        assert table.allowed(status) <= set(status_type)


@pytest.mark.parametrize(("table", "status_type", "initial"), TABLES)
def test_every_status_can_be_reached_from_the_initial_one(
    table: TransitionTable, status_type: type[StrEnum], initial: StrEnum
) -> None:
    assert table.reachable_from(initial) == set(status_type)


def test_terminal_statuses() -> None:
    assert JOB.terminal == {JS.COMPLETED, JS.FAILED}
    assert CHUNK.terminal == {CS.DONE}
    assert ITEM.terminal == {IS.NOT_FOUND, IS.FORBIDDEN, IS.COMPLETED, IS.SKIPPED}
    assert DOWNLOAD.terminal == {DS.COMPLETED, DS.FAILED}
    assert WORKER.terminal == frozenset()


def test_terminal_statuses_have_no_way_out() -> None:
    for table, status_type, _ in TABLES:
        for status in status_type:
            assert table.is_terminal(status) == (not table.allowed(status))


@pytest.mark.parametrize(
    ("table", "path"),
    [
        (JOB, [JS.CREATED, JS.VALIDATING, JS.RUNNING, JS.COMPLETED]),
        (JOB, [JS.RUNNING, JS.PAUSING, JS.PAUSED, JS.RUNNING]),
        (JOB, [JS.RUNNING, JS.STOPPING, JS.STOPPED, JS.RUNNING]),
        (JOB, [JS.PAUSED, JS.STOPPING, JS.STOPPED]),
        (CHUNK, [CS.PENDING, CS.LEASED, CS.DONE]),
        (CHUNK, [CS.LEASED, CS.PENDING, CS.LEASED]),  # reaper вернул блок, его взял другой агент
        (CHUNK, [CS.LEASED, CS.FAILED, CS.PENDING]),
        (
            ITEM,
            [IS.PENDING, IS.CHECKING, IS.FOUND, IS.DOWNLOAD_QUEUED, IS.DOWNLOADING, IS.COMPLETED],
        ),
        (ITEM, [IS.CHECKING, IS.RATE_LIMITED, IS.RETRY_WAIT, IS.CHECKING, IS.NOT_FOUND]),
        (ITEM, [IS.DOWNLOADING, IS.DOWNLOAD_QUEUED, IS.DOWNLOADING]),  # агент пропал
        (ITEM, [IS.CHECKING, IS.PENDING]),
        (ITEM, [IS.FAILED, IS.PENDING]),  # повтор ошибочных
        (DOWNLOAD, [DS.DOWNLOADING, DS.COMPLETED]),
        (DOWNLOAD, [DS.DOWNLOADING, DS.FAILED]),
        (WORKER, [WS.OFFLINE, WS.ONLINE, WS.OFFLINE, WS.DISABLED, WS.OFFLINE]),
    ],
)
def test_expected_paths_are_allowed(table: TransitionTable, path: list[StrEnum]) -> None:
    for current, new in zip(path, path[1:], strict=False):
        assert table.can(current, new), f"{current.value} -> {new.value}"
        table.ensure(current, new)


@pytest.mark.parametrize(
    ("table", "current", "new"),
    [
        (JOB, JS.CREATED, JS.RUNNING),  # минуя validating
        (JOB, JS.CREATED, JS.COMPLETED),
        (JOB, JS.COMPLETED, JS.RUNNING),
        (JOB, JS.FAILED, JS.RUNNING),
        (JOB, JS.STOPPED, JS.PAUSED),
        (JOB, JS.RUNNING, JS.PAUSED),  # пауза идёт через pausing
        (JOB, JS.RUNNING, JS.STOPPED),  # стоп идёт через stopping
        (CHUNK, CS.PENDING, CS.DONE),  # без аренды
        (CHUNK, CS.PENDING, CS.FAILED),
        (CHUNK, CS.DONE, CS.PENDING),
        (CHUNK, CS.DONE, CS.LEASED),
        (ITEM, IS.PENDING, IS.FOUND),  # без проверки
        (ITEM, IS.FORBIDDEN, IS.PENDING),  # 401/403 не повторяем
        (ITEM, IS.FORBIDDEN, IS.CHECKING),
        (ITEM, IS.NOT_FOUND, IS.CHECKING),
        (ITEM, IS.COMPLETED, IS.PENDING),
        (ITEM, IS.FOUND, IS.COMPLETED),  # без загрузки
        (ITEM, IS.NOT_FOUND, IS.FOUND),
        (DOWNLOAD, DS.FAILED, DS.DOWNLOADING),
        (DOWNLOAD, DS.COMPLETED, DS.FAILED),
        (WORKER, WS.DISABLED, WS.ONLINE),  # сначала offline
    ],
)
def test_shortcuts_and_resurrections_are_refused(
    table: TransitionTable, current: StrEnum, new: StrEnum
) -> None:
    assert not table.can(current, new)
    with pytest.raises(InvalidTransitionError) as info:
        table.ensure(current, new)
    assert current.value in str(info.value)
    assert new.value in str(info.value)
    assert info.value.table == table.name


def test_same_status_is_not_a_transition() -> None:
    assert not CHUNK.can(CS.LEASED, CS.LEASED)
    with pytest.raises(InvalidTransitionError):
        CHUNK.ensure(CS.DONE, CS.DONE)


def test_forbidden_is_final_so_401_403_are_never_retried() -> None:
    assert ITEM.is_terminal(IS.FORBIDDEN)
    assert ITEM.reachable_from(IS.FORBIDDEN) == {IS.FORBIDDEN}


def test_a_table_must_cover_every_status() -> None:
    with pytest.raises(ValueError, match="no row"):
        TransitionTable("broken", DownloadStatus, {DS.DOWNLOADING: [DS.COMPLETED]})


def test_a_table_rejects_self_loops_and_foreign_targets() -> None:
    rows = {DS.DOWNLOADING: [DS.DOWNLOADING], DS.COMPLETED: [], DS.FAILED: []}
    with pytest.raises(ValueError, match="itself"):
        TransitionTable("loop", DownloadStatus, rows)
    foreign = {DS.DOWNLOADING: [CS.DONE], DS.COMPLETED: [], DS.FAILED: []}
    with pytest.raises(ValueError, match="unknown target"):
        TransitionTable("foreign", DownloadStatus, foreign)  # type: ignore[arg-type]


def test_item_rank_covers_every_status_and_orders_the_happy_path() -> None:
    from coordinator.domain.states import ITEM_RANK, item_outranks

    assert set(ITEM_RANK) == set(ItemStatus)
    path = [
        IS.PENDING,
        IS.CHECKING,
        IS.RATE_LIMITED,
        IS.RETRY_WAIT,
        IS.FAILED,
        IS.FOUND,
        IS.DOWNLOAD_QUEUED,
        IS.DOWNLOADING,
        IS.COMPLETED,
    ]
    for lower, higher in zip(path, path[1:], strict=False):
        assert item_outranks(higher, lower)
        assert not item_outranks(lower, higher)
        assert not item_outranks(lower, lower)


def test_final_outcomes_are_equally_mature_so_the_first_one_stays() -> None:
    from coordinator.domain.states import item_outranks

    outcomes = [IS.NOT_FOUND, IS.FORBIDDEN, IS.FOUND, IS.CANCELLED]
    assert not any(item_outranks(a, b) for a in outcomes for b in outcomes)


def test_a_failed_item_can_be_fixed_by_a_real_outcome_but_not_the_other_way() -> None:
    from coordinator.domain.states import item_outranks

    assert item_outranks(IS.NOT_FOUND, IS.FAILED)
    assert not item_outranks(IS.FAILED, IS.NOT_FOUND)
    assert not item_outranks(IS.CHECKING, IS.COMPLETED)
