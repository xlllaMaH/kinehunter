"""Сессия терминала (9.06–9.08): ввод, журнал, denylist, простой, права (без сети и SSH)."""

import asyncio
from collections.abc import Awaitable, Callable

import pytest
from coordinator.ssh.terminal import (
    HIDDEN,
    ClientMessage,
    InputFilter,
    JournalEntry,
    OutputWatcher,
    TerminalSession,
    clean_for_journal,
)

from shared import logs


def feed(f: InputFilter, text: str, secret: bool = False):  # type: ignore[no-untyped-def]
    return f.feed(text, asks_for_secret=secret)


# --- фильтр ввода ---


def test_a_typed_command_is_forwarded_and_journalled() -> None:
    f = InputFilter()
    result = feed(f, "ls -la\r")
    assert result.forward == "ls -la\r"
    assert result.entries == [JournalEntry("command", "ls -la", edited=False)]
    assert result.notices == []


def test_typing_in_pieces_gives_the_same_line() -> None:
    f = InputFilter()
    for piece in ("l", "s ", "-l", "a"):
        assert feed(f, piece).entries == []
    assert feed(f, "\r").entries == [JournalEntry("command", "ls -la")]


def test_backspace_and_ctrl_u_edit_the_recorded_line() -> None:
    f = InputFilter()
    assert feed(f, "lss\x7f\r").entries[0].line == "ls"
    assert feed(f, "garbage\x15pwd\r").entries[0].line == "pwd"
    assert feed(f, "abc\x03\r").entries == []  # Ctrl-C сбросил строку, пустой Enter не пишется


def test_a_blocked_line_is_replaced_by_ctrl_c_and_explained() -> None:
    f = InputFilter()
    result = feed(f, "rm -rf /\r")
    assert result.forward == "rm -rf /\x03"  # Enter не дошёл до оболочки
    assert "\r" not in result.forward
    assert result.entries == [
        JournalEntry("blocked", "rm -rf /", False, "recursive delete of a system or home directory")
    ]
    assert result.notices and "blocked by policy" in result.notices[0]
    # после запрета фильтр работает дальше
    assert feed(f, "ls\r").entries == [JournalEntry("command", "ls")]


def test_pasted_text_with_several_lines_is_checked_line_by_line() -> None:
    f = InputFilter()
    result = feed(f, "echo one\nreboot\necho two\n")
    assert [e.kind for e in result.entries] == ["command", "blocked", "command"]
    assert result.forward.count("\x03") == 1


def test_bracketed_paste_markers_do_not_count_as_editing() -> None:
    f = InputFilter()
    result = feed(f, "\x1b[200~echo hi\x1b[201~\r")
    assert result.entries == [JournalEntry("command", "echo hi", edited=False)]
    assert result.forward == "\x1b[200~echo hi\x1b[201~\r"


def test_arrows_and_tab_mark_the_line_as_edited() -> None:
    f = InputFilter()
    assert feed(f, "ls\x1b[A\r").entries[0].edited is True  # стрелка вверх: история
    assert feed(f, "cd /va\t\r").entries[0].edited is True  # Tab
    assert feed(f, "pwd\r").entries[0].edited is False  # флаг не залипает


def test_an_escape_sequence_split_between_chunks_is_still_understood() -> None:
    f = InputFilter()
    feed(f, "ls\x1b")
    feed(f, "[")
    feed(f, "D")
    assert feed(f, "\r").entries[0].edited is True


def test_an_empty_enter_is_forwarded_but_not_journalled() -> None:
    f = InputFilter()
    result = feed(f, "\r\r")
    assert result.forward == "\r\r" and result.entries == []


def test_a_password_typed_at_a_prompt_is_never_recorded() -> None:
    f = InputFilter()
    result = feed(f, "hunter2-secret\r", secret=True)
    assert result.entries == [JournalEntry("command", HIDDEN)]
    assert "hunter2" not in repr(result.entries)
    assert result.forward == "hunter2-secret\r"  # серверу ввод доходит как есть


def test_the_secret_prompt_applies_only_to_the_first_line_of_a_chunk() -> None:
    f = InputFilter()
    result = feed(f, "pw\rls\r", secret=True)
    assert [e.line for e in result.entries] == [HIDDEN, "ls"]


def test_long_lines_are_cut_for_the_journal() -> None:
    f = InputFilter()
    entry = feed(f, "echo " + "x" * 5000 + "\r").entries[0]
    assert len(entry.line) == 2000


def test_secrets_are_masked_in_the_journal_text() -> None:
    logs.clear_secrets()
    logs.register_secret("topsecret-value-123")
    try:
        masked = clean_for_journal(JournalEntry("command", "export X=topsecret-value-123"))
        assert "topsecret-value-123" not in masked
        bearer = clean_for_journal(
            JournalEntry("command", "curl -H 'Authorization: Bearer abcdefghijk123'")
        )
        assert "abcdefghijk123" not in bearer
    finally:
        logs.clear_secrets()


# --- хвост вывода ---


@pytest.mark.parametrize(
    "tail",
    [
        "[sudo] password for deploy: ",
        "Password: ",
        "Enter passphrase for key '/x': ",
        "\x1b[1mPassword:\x1b[0m ",
    ],
)
def test_password_prompts_are_recognised(tail: str) -> None:
    w = OutputWatcher()
    w.feed(tail.encode())
    assert w.asks_for_secret


@pytest.mark.parametrize("tail", ["deploy@host:~$ ", "Passwords are stored in /etc/shadow\n$ ", ""])
def test_ordinary_output_is_not_a_secret_prompt(tail: str) -> None:
    w = OutputWatcher()
    w.feed(tail.encode())
    assert not w.asks_for_secret


# --- сессия ---


class FakeStream:
    def __init__(self) -> None:
        self.queue: asyncio.Queue[bytes] = asyncio.Queue()
        self.written: list[bytes] = []

    def write(self, data: bytes) -> None:
        self.written.append(data)

    async def read(self, n: int) -> bytes:
        return await self.queue.get()


class FakeProcess:
    def __init__(self) -> None:
        self.stdin = FakeStream()
        self.stdout = FakeStream()
        self.sizes: list[tuple[int, int]] = []
        self.closed = False

    def change_terminal_size(
        self, width: int, height: int, pixwidth: int = 0, pixheight: int = 0
    ) -> None:
        self.sizes.append((width, height))

    def close(self) -> None:
        self.closed = True


class Harness:
    def __init__(self, **options: object) -> None:
        self.process = FakeProcess()
        self.output: list[bytes] = []
        self.journal: list[JournalEntry] = []
        self.inbox: asyncio.Queue[ClientMessage | None] = asyncio.Queue()
        self.session = TerminalSession(
            self.process,
            send_output=self._out,
            journal=self._log,
            **options,  # type: ignore[arg-type]
        )
        self.task: asyncio.Task[str] | None = None

    async def _out(self, data: bytes) -> None:
        self.output.append(data)

    async def _log(self, entry: JournalEntry) -> None:
        self.journal.append(entry)

    async def _receive(self) -> ClientMessage | None:
        return await self.inbox.get()

    def start(self) -> None:
        self.task = asyncio.create_task(self.session.run(self._receive))

    async def type(self, text: str) -> None:
        await self.inbox.put(ClientMessage("input", text))
        await asyncio.sleep(0.02)

    async def result(self) -> str:
        assert self.task is not None
        return await asyncio.wait_for(self.task, 5)


async def test_input_reaches_the_server_and_output_reaches_the_browser() -> None:
    h = Harness()
    h.start()
    await h.type("echo hi\r")
    await h.process.stdout.queue.put(b"hi\r\n")
    await asyncio.sleep(0.02)
    assert b"".join(h.process.stdin.written) == b"echo hi\r"
    assert b"".join(h.output) == b"hi\r\n"
    assert h.journal == [JournalEntry("command", "echo hi")]
    await h.inbox.put(None)
    assert await h.result() == "client_closed"
    assert h.process.closed


async def test_a_blocked_command_never_reaches_the_server_and_the_user_is_told() -> None:
    h = Harness()
    h.start()
    await h.type("reboot\r")
    assert b"".join(h.process.stdin.written) == b"reboot\x03"
    assert any(b"blocked by policy" in chunk for chunk in h.output)
    assert [e.kind for e in h.journal] == ["blocked"]
    await h.inbox.put(None)
    await h.result()


async def test_a_password_after_the_prompt_is_hidden_in_the_journal() -> None:
    h = Harness()
    h.start()
    await h.process.stdout.queue.put(b"[sudo] password for deploy: ")
    await asyncio.sleep(0.02)
    await h.type("my-password-1\r")
    assert h.journal == [JournalEntry("command", HIDDEN)]
    await h.inbox.put(None)
    await h.result()


async def test_resize_is_applied_within_sane_limits() -> None:
    h = Harness()
    h.start()
    await h.inbox.put(ClientMessage("resize", cols=120, rows=40))
    await h.inbox.put(ClientMessage("resize", cols=0, rows=40))
    await h.inbox.put(ClientMessage("resize", cols=99999, rows=40))
    await asyncio.sleep(0.05)
    assert h.process.sizes == [(120, 40)]
    await h.inbox.put(None)
    await h.result()


async def test_idle_sessions_are_closed() -> None:
    h = Harness(idle_timeout_s=0.3)
    h.start()
    assert await h.result() == "idle_timeout"
    assert h.process.closed


async def test_typing_keeps_the_session_alive_but_output_alone_does_not() -> None:
    h = Harness(idle_timeout_s=0.4)
    h.start()
    for _ in range(4):
        await h.type("x")
        await h.process.stdout.queue.put(b"noise")
        await asyncio.sleep(0.15)
    assert not h.task.done()  # type: ignore[union-attr]
    assert await h.result() == "idle_timeout"  # затем молчание: вывод простой не отменяет


async def test_the_session_has_a_total_time_limit() -> None:
    h = Harness(idle_timeout_s=10, max_duration_s=0.3)
    h.start()
    await h.type("x")
    assert await h.result() == "max_duration"


async def test_revoked_rights_close_the_session() -> None:
    state = {"allowed": True}

    async def allowed() -> bool:
        return state["allowed"]

    h = Harness(still_allowed=allowed, recheck_every_s=0.1, idle_timeout_s=10)
    h.start()
    await asyncio.sleep(0.2)
    assert not h.task.done()  # type: ignore[union-attr]
    state["allowed"] = False
    assert await h.result() == "revoked"


async def test_the_server_closing_the_shell_ends_the_session() -> None:
    h = Harness()
    h.start()
    await h.process.stdout.queue.put(b"")
    assert await h.result() == "process_exit"


Receiver = Callable[[], Awaitable[ClientMessage | None]]
