"""Сессия терминала (9.06–9.08): мост между браузером и SSH-оболочкой сервера.

Три части:
- `InputFilter` читает ввод посимвольно, собирает строку, на Enter сверяет её с denylist
  (`policy.py`) и либо пропускает, либо вместо Enter шлёт Ctrl-C (команда не выполняется);
  попутно готовит записи журнала. Пароли не пишутся: если перед Enter сервер показал приглашение
  «Password:», строка считается секретом и в журнал попадает как `[hidden input]`.
- `OutputWatcher` помнит хвост вывода (без управляющих последовательностей) для этого определения.
- `TerminalSession` гоняет данные туда и обратно, закрывает сессию по простою 10 минут, по
  общему сроку и когда у пользователя отозвали права.

Журнал строится по нажатым клавишам: если строка правилась стрелками, историей или Tab, её вид на
сервере может отличаться от записи, запись помечается `edited`. Это приближение, а не запись
экрана.
"""

import asyncio
import contextlib
import logging
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

from coordinator.ssh.policy import check_line
from shared import logs

logger = logging.getLogger("coordinator.terminal")

IDLE_TIMEOUT_S = 600  # 10 минут без ввода
MAX_DURATION_S = 8 * 3600
RECHECK_EVERY_S = 30
MAX_LINE_CHARS = 2000  # длиннее в журнал не пишем: вставленный файл не должен раздуть таблицу
HIDDEN = "[hidden input]"

_ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[@-Z\\-_]")
_PROMPT = re.compile(r"(?i)(password|passphrase|пароль|passcode|pin)[^\n:]{0,40}:\s*$")
_CTRL_C = "\x03"


@dataclass(frozen=True)
class JournalEntry:
    kind: Literal["command", "blocked"]
    line: str
    edited: bool = False
    reason: str | None = None


@dataclass
class FilterResult:
    forward: str = ""
    entries: list[JournalEntry] = field(default_factory=list)
    notices: list[str] = field(default_factory=list)  # что показать человеку в терминале


class OutputWatcher:
    """Хвост вывода без управляющих последовательностей: по нему узнаём приглашение пароля."""

    def __init__(self, keep: int = 160) -> None:
        self._keep = keep
        self.tail = ""

    def feed(self, data: bytes) -> None:
        text = _ANSI.sub("", data.decode("utf-8", errors="replace")).replace("\r", "")
        self.tail = (self.tail + text)[-self._keep :]

    @property
    def asks_for_secret(self) -> bool:
        return _PROMPT.search(self.tail) is not None


class InputFilter:
    """Посимвольный разбор ввода: строка, denylist, журнал. Состояние живёт между вызовами."""

    def __init__(self, check: Callable[[str], Any] = check_line) -> None:
        self._check = check
        self._line: list[str] = []
        self._edited = False
        self._escape: str | None = None  # начатая, но не законченная управляющая последовательность

    def feed(self, data: str, *, asks_for_secret: bool = False) -> FilterResult:
        result = FilterResult()
        out: list[str] = []
        for ch in data:
            if self._escape is not None:
                self._escape += ch
                out.append(ch)
                if self._escape_finished():
                    self._finish_escape()
                continue
            if ch == "\x1b":
                self._escape = ch
                out.append(ch)
            elif ch in "\r\n":
                out.append(self._enter(result, asks_for_secret))
                asks_for_secret = False  # приглашение относилось только к первой строке
            elif ch in "\x7f\x08":
                if self._line:
                    self._line.pop()
                out.append(ch)
            elif ch in "\x03\x15\x04":  # Ctrl-C, Ctrl-U, Ctrl-D
                if ch != "\x04" or not self._line:
                    self._reset()
                out.append(ch)
            elif ch == "\x17":  # Ctrl-W: стереть слово
                text = "".join(self._line).rstrip()
                self._line = list(text.rsplit(" ", 1)[0] + " ") if " " in text else []
                self._edited = True
                out.append(ch)
            elif ch == "\t":
                self._edited = True  # дополнение допишет строку на стороне сервера
                out.append(ch)
            else:
                if ch.isprintable():
                    self._line.append(ch)
                out.append(ch)
        result.forward = "".join(out)
        return result

    def _reset(self) -> None:
        self._line = []
        self._edited = False

    def _escape_finished(self) -> bool:
        seq = self._escape or ""
        if len(seq) < 2:
            return False
        if seq[1] in "[O":
            return len(seq) >= 3 and "@" <= seq[-1] <= "~"
        return True  # ESC и один символ (Alt-клавиша)

    def _finish_escape(self) -> None:
        seq = self._escape or ""
        self._escape = None
        if seq in ("\x1b[200~", "\x1b[201~"):
            return  # вставка из буфера: сами символы разбираются как набранные
        self._edited = True  # стрелки, Home, End, Delete, история: строка могла измениться

    def _enter(self, result: FilterResult, secret: bool) -> str:
        line = "".join(self._line)
        edited = self._edited
        self._reset()
        if secret:
            result.entries.append(JournalEntry("command", HIDDEN, edited=False))
            return "\r"
        if not line.strip():
            return "\r"
        verdict = self._check(line)
        if verdict.blocked:
            result.entries.append(
                JournalEntry("blocked", line[:MAX_LINE_CHARS], edited, verdict.reason)
            )
            result.notices.append(f"blocked by policy: {verdict.reason}")
            return _CTRL_C  # оболочка сбрасывает набранную строку вместо выполнения
        result.entries.append(JournalEntry("command", line[:MAX_LINE_CHARS], edited))
        return "\r"


def clean_for_journal(entry: JournalEntry) -> str:
    """Строка для журнала: известные секреты и шаблоны (Bearer, JWT, пароль в адресе) закрашены."""
    return logs.mask_text(entry.line)


class Process(Protocol):
    """То, что нужно от SSH-процесса (asyncssh.SSHClientProcess): ввод, вывод, размер окна."""

    stdin: Any
    stdout: Any

    def change_terminal_size(
        self, width: int, height: int, pixwidth: int = 0, pixheight: int = 0
    ) -> None: ...
    def close(self) -> None: ...


@dataclass(frozen=True)
class ClientMessage:
    kind: Literal["input", "resize"]
    data: str = ""
    cols: int = 0
    rows: int = 0


class SessionEnded(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


Journal = Callable[[JournalEntry], Awaitable[None]]


class TerminalSession:
    def __init__(
        self,
        process: Process,
        *,
        send_output: Callable[[bytes], Awaitable[None]],
        journal: Journal,
        still_allowed: Callable[[], Awaitable[bool]] | None = None,
        idle_timeout_s: float = IDLE_TIMEOUT_S,
        max_duration_s: float = MAX_DURATION_S,
        recheck_every_s: float = RECHECK_EVERY_S,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._process = process
        self._send_output = send_output
        self._journal = journal
        self._still_allowed = still_allowed
        self._idle_timeout_s = idle_timeout_s
        self._max_duration_s = max_duration_s
        self._recheck_every_s = recheck_every_s
        self._clock = clock
        self._watcher = OutputWatcher()
        self._filter = InputFilter()
        self._last_input = clock()
        self._started = clock()

    async def _pump_output(self) -> None:
        while True:
            try:
                chunk = await self._process.stdout.read(4096)
            except Exception:  # соединение оборвалось: оболочка закрыта или связь потеряна
                ended = getattr(self._process, "exit_status", None) is not None
                raise SessionEnded("process_exit" if ended else "connection_lost") from None
            if not chunk:
                raise SessionEnded("process_exit")
            data = chunk if isinstance(chunk, bytes) else chunk.encode()
            self._watcher.feed(data)
            await self._send_output(data)

    async def _handle(self, message: ClientMessage) -> None:
        if message.kind == "resize":
            if 1 <= message.cols <= 500 and 1 <= message.rows <= 200:
                self._process.change_terminal_size(message.cols, message.rows)
            return
        self._last_input = self._clock()
        result = self._filter.feed(message.data, asks_for_secret=self._watcher.asks_for_secret)
        for entry in result.entries:
            await self._journal(entry)
        for notice in result.notices:
            await self._send_output(f"\r\n\x1b[31m[{notice}]\x1b[0m\r\n".encode())
        if result.forward:
            self._process.stdin.write(result.forward.encode())

    async def _pump_input(self, receive: Callable[[], Awaitable[ClientMessage | None]]) -> None:
        while True:
            message = await receive()
            if message is None:
                raise SessionEnded("client_closed")
            await self._handle(message)

    async def _watchdog(self) -> None:
        last_check = self._clock()
        while True:
            await asyncio.sleep(min(1.0, self._idle_timeout_s / 4))
            now = self._clock()
            if now - self._last_input >= self._idle_timeout_s:
                raise SessionEnded("idle_timeout")
            if now - self._started >= self._max_duration_s:
                raise SessionEnded("max_duration")
            if self._still_allowed is not None and now - last_check >= self._recheck_every_s:
                last_check = now
                if not await self._still_allowed():
                    raise SessionEnded("revoked")

    async def run(self, receive: Callable[[], Awaitable[ClientMessage | None]]) -> str:
        """Работает до конца сессии и возвращает причину (idle_timeout, client_closed и т. п.)."""
        tasks = [
            asyncio.create_task(self._pump_output()),
            asyncio.create_task(self._pump_input(receive)),
            asyncio.create_task(self._watchdog()),
        ]
        reason = "error"
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                exc = task.exception()
                if isinstance(exc, SessionEnded):
                    reason = exc.reason
                elif exc is not None:
                    logger.warning("terminal session ended with %s", type(exc).__name__)
        finally:
            for task in tasks:
                task.cancel()
            for task in tasks:
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task
            with contextlib.suppress(Exception):
                self._process.close()
        return reason
