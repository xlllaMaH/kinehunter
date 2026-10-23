"""Разрешённые переходы статусов задания, блока, элемента, загрузки и агента.

Статус меняется только через эти таблицы (`ensure`). Переход в тот же статус не считается
переходом: повторное сообщение агента (at-least-once) обрабатывается вызывающим кодом как
«ничего не изменилось», а не как ошибка таблицы.
"""

from collections.abc import Iterable, Mapping
from enum import StrEnum

from shared.statuses import ChunkStatus, DownloadStatus, ItemStatus, JobStatus, WorkerStatus


class InvalidTransitionError(ValueError):
    """Такого перехода нет в таблице: кто-то пытается обойти жизненный цикл."""

    def __init__(self, table: str, current: StrEnum, new: StrEnum) -> None:
        super().__init__(f"{table}: transition {current.value} -> {new.value} is not allowed")
        self.table = table
        self.current = current
        self.new = new


class TransitionTable[S: StrEnum]:
    def __init__(
        self, name: str, status_type: type[S], transitions: Mapping[S, Iterable[S]]
    ) -> None:
        self.name = name
        self._allowed: dict[S, frozenset[S]] = {s: frozenset(t) for s, t in transitions.items()}
        missing = set(status_type) - set(self._allowed)
        if missing:
            raise ValueError(f"{name}: no row for {sorted(m.value for m in missing)}")
        for current, targets in self._allowed.items():
            if current in targets:
                raise ValueError(f"{name}: {current.value} must not transition to itself")
            if not targets <= set(status_type):
                raise ValueError(f"{name}: unknown target from {current.value}")

    def allowed(self, current: S) -> frozenset[S]:
        return self._allowed[current]

    def can(self, current: S, new: S) -> bool:
        return new in self._allowed[current]

    def ensure(self, current: S, new: S) -> None:
        if not self.can(current, new):
            raise InvalidTransitionError(self.name, current, new)

    def is_terminal(self, current: S) -> bool:
        return not self._allowed[current]

    @property
    def terminal(self) -> frozenset[S]:
        return frozenset(s for s, targets in self._allowed.items() if not targets)

    def reachable_from(self, start: S) -> frozenset[S]:
        seen = {start}
        todo = [start]
        while todo:
            for nxt in self._allowed[todo.pop()]:
                if nxt not in seen:
                    seen.add(nxt)
                    todo.append(nxt)
        return frozenset(seen)


JS, CS, IS, DS, WS = JobStatus, ChunkStatus, ItemStatus, DownloadStatus, WorkerStatus

# created -> validating -> running; pause и stop проходят через промежуточные pausing / stopping,
# пока агенты возвращают блоки. Остановленное задание можно продолжить с сохранённого next_id.
JOB = TransitionTable(
    "job",
    JobStatus,
    {
        JS.CREATED: [JS.VALIDATING, JS.STOPPED],
        JS.VALIDATING: [JS.RUNNING, JS.FAILED, JS.STOPPED],
        JS.RUNNING: [JS.PAUSING, JS.STOPPING, JS.COMPLETED, JS.FAILED],
        JS.PAUSING: [JS.PAUSED, JS.RUNNING, JS.STOPPING, JS.FAILED],
        JS.PAUSED: [JS.RUNNING, JS.STOPPING, JS.FAILED],
        JS.STOPPING: [JS.STOPPED, JS.FAILED],
        JS.STOPPED: [JS.RUNNING],
        JS.COMPLETED: [],
        JS.FAILED: [],
    },
)

# leased -> pending: аренда истекла (reaper) или блок возвращён при паузе.
# failed -> pending: повтор.
CHUNK = TransitionTable(
    "chunk",
    ChunkStatus,
    {
        CS.PENDING: [CS.LEASED],
        CS.LEASED: [CS.PENDING, CS.DONE, CS.FAILED],
        CS.DONE: [],
        CS.FAILED: [CS.PENDING],
    },
)

# 404 (not_found) и 401/403 (forbidden) окончательные: статус forbidden не обходим и не повторяем.
# checking -> pending и downloading -> download_queued: агент пропал, работу подберёт другой.
# failed / cancelled -> pending: повтор ошибочных и продолжение остановленного задания.
ITEM = TransitionTable(
    "item",
    ItemStatus,
    {
        IS.PENDING: [IS.CHECKING, IS.CANCELLED],
        IS.CHECKING: [
            IS.NOT_FOUND,
            IS.FOUND,
            IS.FORBIDDEN,
            IS.RATE_LIMITED,
            IS.RETRY_WAIT,
            IS.FAILED,
            IS.PENDING,
            IS.CANCELLED,
        ],
        IS.RATE_LIMITED: [IS.RETRY_WAIT, IS.FAILED, IS.CANCELLED],
        IS.RETRY_WAIT: [IS.CHECKING, IS.FAILED, IS.CANCELLED],
        IS.NOT_FOUND: [],
        IS.FORBIDDEN: [],
        IS.FOUND: [IS.DOWNLOAD_QUEUED, IS.SKIPPED, IS.CANCELLED],
        IS.DOWNLOAD_QUEUED: [IS.DOWNLOADING, IS.SKIPPED, IS.FAILED, IS.CANCELLED],
        IS.DOWNLOADING: [IS.COMPLETED, IS.FAILED, IS.DOWNLOAD_QUEUED, IS.CANCELLED],
        IS.COMPLETED: [],
        IS.SKIPPED: [],
        IS.FAILED: [IS.PENDING],
        IS.CANCELLED: [IS.PENDING],
    },
)

# Неудавшаяся попытка не оживает: повтор делается новой записью downloads.
DOWNLOAD = TransitionTable(
    "download",
    DownloadStatus,
    {
        DS.DOWNLOADING: [DS.COMPLETED, DS.FAILED],
        DS.COMPLETED: [],
        DS.FAILED: [],
    },
)

WORKER = TransitionTable(
    "worker",
    WorkerStatus,
    {
        WS.ONLINE: [WS.OFFLINE, WS.DISABLED],
        WS.OFFLINE: [WS.ONLINE, WS.DISABLED],
        WS.DISABLED: [WS.OFFLINE],
    },
)


# Порядок зрелости статуса элемента для записи результатов агента (`items.upsert_many`):
# результат записывается, только если он зрелее сохранённого. Статус никогда не откатывается
# назад (`completed` нельзя перезаписать на `checking`), а повтор того же результата ничего
# не меняет. Таблица ITEM выше описывает жизненный цикл по шагам, но агент присылает итоги, а не
# каждый шаг: после `retry_wait` приходит сразу `not_found`, поэтому строгие переходы тут не
# годятся. `failed` ниже настоящих итогов: повторная проверка другим агентом может его исправить.
ITEM_RANK: dict[ItemStatus, int] = {
    IS.PENDING: 0,
    IS.CHECKING: 1,
    IS.RATE_LIMITED: 2,
    IS.RETRY_WAIT: 3,
    IS.FAILED: 4,
    IS.NOT_FOUND: 5,
    IS.FORBIDDEN: 5,
    IS.FOUND: 5,
    IS.CANCELLED: 5,
    IS.DOWNLOAD_QUEUED: 6,
    IS.DOWNLOADING: 7,
    IS.COMPLETED: 8,
    IS.SKIPPED: 8,
}


def item_outranks(new: ItemStatus, current: ItemStatus) -> bool:
    """Новый результат зрелее сохранённого и может его заменить."""
    return ITEM_RANK[new] > ITEM_RANK[current]
