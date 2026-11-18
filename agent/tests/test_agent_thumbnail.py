"""Съёмка кадра-превью (11.14): ffmpeg подменён, проверяем команду, повтор с нуля и очистку."""

import asyncio
from pathlib import Path

from agent.thumbnail import JPEG_MAGIC, make_thumbnail

JPEG = JPEG_MAGIC + b"\x00" * 50


class Runner:
    """Подмена ffmpeg: по очереди отдаёт заготовленные ответы и пишет «кадр» по просьбе."""

    def __init__(self, *results: tuple[int, bytes | None]) -> None:
        self.results = list(results)
        self.commands: list[list[str]] = []

    async def __call__(self, command: list[str]) -> tuple[int, str]:
        self.commands.append(command)
        code, content = self.results.pop(0)
        if content is not None:
            await asyncio.to_thread(Path(command[-1]).write_bytes, content)
        return code, "stderr tail"


async def test_a_frame_is_taken_at_one_second_and_scaled(tmp_path: Path) -> None:
    out = tmp_path / "thumb.jpg"
    runner = Runner((0, JPEG))
    assert await make_thumbnail(tmp_path / "v.mp4", out, runner=runner) is True
    assert out.read_bytes() == JPEG
    command = runner.commands[0]
    assert command[command.index("-ss") + 1] == "1.0"
    assert "scale=320:-2" in command and command[-1] == str(out)
    assert command[:2] == ["ffmpeg", "-nostdin"]


async def test_a_short_clip_falls_back_to_the_first_frame(tmp_path: Path) -> None:
    out = tmp_path / "thumb.jpg"
    runner = Runner((0, None), (0, JPEG))  # на первой секунде кадра нет: пусто
    assert await make_thumbnail(tmp_path / "v.mp4", out, runner=runner) is True
    assert [c[c.index("-ss") + 1] for c in runner.commands] == ["1.0", "0.0"]


async def test_a_file_that_is_not_a_jpeg_is_refused_and_removed(tmp_path: Path) -> None:
    out = tmp_path / "thumb.jpg"
    runner = Runner((0, b"not a picture"), (0, b"still not"))
    assert await make_thumbnail(tmp_path / "v.mp4", out, runner=runner) is False
    assert not out.exists()


async def test_ffmpeg_errors_give_no_thumbnail(tmp_path: Path) -> None:
    out = tmp_path / "thumb.jpg"
    runner = Runner((1, None), (1, None))
    assert await make_thumbnail(tmp_path / "v.mp4", out, runner=runner) is False


async def test_a_missing_ffmpeg_stops_at_once(tmp_path: Path) -> None:
    runner = Runner((127, None))
    assert await make_thumbnail(tmp_path / "v.mp4", tmp_path / "t.jpg", runner=runner) is False
    assert len(runner.commands) == 1  # второй попытки нет: ffmpeg не появится


async def test_a_crash_of_the_runner_does_not_propagate(tmp_path: Path) -> None:
    async def boom(command: list[str]) -> tuple[int, str]:
        raise RuntimeError("boom")

    assert await make_thumbnail(tmp_path / "v.mp4", tmp_path / "t.jpg", runner=boom) is False


async def test_a_huge_file_is_not_accepted_as_a_thumbnail(tmp_path: Path) -> None:
    out = tmp_path / "thumb.jpg"
    runner = Runner((0, JPEG + b"\x00" * (600 * 1024)), (0, JPEG + b"\x00" * (600 * 1024)))
    assert await make_thumbnail(tmp_path / "v.mp4", out, runner=runner) is False
