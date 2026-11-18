"""Постер сайта как превью (11.16): разбор страницы, скачивание и сохранение рядом с видео."""

from pathlib import Path

import httpx
import pytest
from agent.downloader import DownloadOutcome
from agent.downloadq import DownloadJob
from agent.extractor import extract_page, extract_poster_url
from agent.poster import POSTER_MAX_BYTES, fetch_poster, read_poster, sniff_image
from agent.ratelimit import RateLimiter
from agent.target import TargetClient
from test_agent_downloader import BASE, MANIFEST, Harness, happy

JPEG = bytes([0xFF, 0xD8, 0xFF, 0xE0]) + b"poster-body" * 30
PNG = bytes([0x89, 0x50, 0x4E, 0x47, 0x0D, 0x0A, 0x1A, 0x0A]) + b"png-body" * 10
WEBP = b"RIFF\x24\x00\x00\x00WEBPVP8 " + b"webp-body" * 10
PAGE = "http://mock:8001/slug"

# --- разбор страницы ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("meta", "expected"),
    [
        (
            '<meta name="twitter:image" content="https://cdn.example/p/1.jpg">',
            "https://cdn.example/p/1.jpg",
        ),
        (
            '<meta property="og:image" content="https://cdn.example/p/2.jpg">',
            "https://cdn.example/p/2.jpg",
        ),
        (
            '<meta content="https://cdn.example/p/3.jpg" name="twitter:image">',
            "https://cdn.example/p/3.jpg",
        ),
        (
            '<meta content="https://cdn.example/p/4.jpg" property="og:image"/>',
            "https://cdn.example/p/4.jpg",
        ),
        (
            '<META NAME="TWITTER:IMAGE" CONTENT="https://cdn.example/p/5.jpg">',
            "https://cdn.example/p/5.jpg",
        ),
        (
            '<meta name="twitter:image:src" content="https://cdn.example/p/6.jpg">',
            "https://cdn.example/p/6.jpg",
        ),
        (
            '<meta name="twitter:image" content="/posters/x/poster.jpg">',
            "http://mock:8001/posters/x/poster.jpg",
        ),
        (
            '<meta name="twitter:image" content="https://cdn.example/p.jpg?a=1&amp;b=2">',
            "https://cdn.example/p.jpg?a=1&b=2",
        ),
    ],
)
def test_the_poster_address_is_found_in_the_page_head(meta: str, expected: str) -> None:
    assert extract_poster_url(f"<html><head>{meta}</head></html>", PAGE) == expected


@pytest.mark.parametrize(
    "meta",
    [
        '<meta name="twitter:image" content="data:image/png;base64,AAAA">',
        '<meta name="twitter:image" content="javascript:alert(1)">',
        '<meta name="twitter:image" content="">',
        '<meta name="description" content="https://cdn.example/not-a-poster.jpg">',
        '<meta name="twitter:image" content="https://cdn.example/' + "a" * 2100 + '">',
    ],
)
def test_odd_poster_addresses_are_ignored(meta: str) -> None:
    assert extract_poster_url(f"<head>{meta}</head>", PAGE) is None


def test_twitter_image_wins_over_og_image_and_the_page_info_carries_it() -> None:
    page = (
        '<head><title>T</title><meta property="og:image" content="https://cdn.example/og.jpg">'
        '<meta name="twitter:image" content="https://cdn.example/tw.jpg"></head>'
    )
    info = extract_page(page, PAGE)
    assert info.title == "T" and info.poster_url == "https://cdn.example/tw.jpg"
    assert extract_page("<head><title>T</title></head>", PAGE).poster_url is None


def test_a_hostile_page_does_not_make_the_parser_slow() -> None:
    page = "<meta " + "name=x " * 20_000 + 'content="https://cdn.example/p.jpg"'
    assert extract_poster_url(page, PAGE) is None  # и вернулся быстро


# --- картинка и сохранение ------------------------------------------------------------------


def test_the_image_type_comes_from_the_file_header() -> None:
    assert sniff_image(JPEG) == "image/jpeg"
    assert sniff_image(PNG) == "image/png"
    assert sniff_image(WEBP) == "image/webp"
    assert sniff_image(b"<html>not an image</html>") is None
    assert sniff_image(b"") is None


def test_read_poster_refuses_non_images_missing_and_huge_files(tmp_path: Path) -> None:
    good = tmp_path / "good"
    good.write_bytes(PNG)
    assert read_poster(good) == (PNG, "image/png")
    assert read_poster(tmp_path / "missing") is None
    text = tmp_path / "text"
    text.write_bytes(b"hello")
    assert read_poster(text) is None
    huge = tmp_path / "huge"
    huge.write_bytes(JPEG + b"\x00" * (POSTER_MAX_BYTES + 1))
    assert read_poster(huge) is None


def make_target(handler) -> TargetClient:  # type: ignore[no-untyped-def]
    limiter = RateLimiter(lambda: 1000.0)
    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return TargetClient(http, limiter=limiter)


async def test_a_poster_is_saved_atomically(tmp_path: Path) -> None:
    dest = tmp_path / "poster.jpg"
    target = make_target(lambda r: httpx.Response(200, content=JPEG))
    assert await fetch_poster(target, f"{BASE}/p.jpg", dest) is True
    assert dest.read_bytes() == JPEG
    assert not (tmp_path / "poster.jpg.tmp").exists()


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(404, text="not found"),
        httpx.Response(403, text="forbidden"),
        httpx.Response(200, text="<html>login</html>"),  # вместо картинки страница входа
        httpx.Response(200, content=b""),
        httpx.Response(200, content=JPEG + b"\x00" * (POSTER_MAX_BYTES + 10)),  # слишком большой
        httpx.Response(500),
    ],
)
async def test_anything_but_a_real_image_means_no_poster(
    tmp_path: Path, response: httpx.Response
) -> None:
    dest = tmp_path / "poster.jpg"
    target = make_target(lambda r: response)
    assert await fetch_poster(target, f"{BASE}/p.jpg", dest) is False
    assert not dest.exists()


async def test_a_network_failure_is_not_an_error(tmp_path: Path) -> None:
    def boom(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down")

    assert await fetch_poster(make_target(boom), f"{BASE}/p.jpg", tmp_path / "p.jpg") is False


# --- в скачивании ---------------------------------------------------------------------------


def with_poster(path: str, attempt: int) -> httpx.Response:
    if path == "/posters/abc/poster.jpg":
        return httpx.Response(200, content=JPEG)
    return happy(path, attempt)


JOB = DownloadJob(
    item_id=5,
    external_id=1_000_042,
    manifest_url=MANIFEST,
    title="Урок",
    poster_url=f"{BASE}/posters/abc/poster.jpg",
)


async def test_the_poster_is_saved_next_to_the_video_after_a_completed_download(
    tmp_path: Path,
) -> None:
    h = Harness(tmp_path, with_poster)
    assert await h.run(JOB) is DownloadOutcome.COMPLETED
    assert h.paths.poster.read_bytes() == JPEG
    assert h.coordinator.dones  # видео отчитано как обычно


async def test_a_missing_poster_does_not_fail_the_download(tmp_path: Path) -> None:
    def script(path: str, attempt: int) -> httpx.Response:
        if path.startswith("/posters/"):
            return httpx.Response(404)
        return happy(path, attempt)

    h = Harness(tmp_path, script)
    assert await h.run(JOB) is DownloadOutcome.COMPLETED
    assert not h.paths.poster.exists()


async def test_a_poster_on_a_foreign_host_is_never_requested(tmp_path: Path) -> None:
    h = Harness(tmp_path, with_poster)
    job = DownloadJob(5, 1_000_042, MANIFEST, "Урок", "http://evil.example/p.jpg")
    assert await h.run(job) is DownloadOutcome.COMPLETED
    assert not h.paths.poster.exists()
    assert not any("evil" in r for r in h.requests)


async def test_a_job_without_a_poster_address_makes_no_poster_request(tmp_path: Path) -> None:
    h = Harness(tmp_path, with_poster)
    job = DownloadJob(5, 1_000_042, MANIFEST, "Урок")
    assert await h.run(job) is DownloadOutcome.COMPLETED
    assert not any(r.startswith("/posters/") for r in h.requests)


async def test_no_poster_is_fetched_when_the_download_failed(tmp_path: Path) -> None:
    def script(path: str, attempt: int) -> httpx.Response:
        if path == "/abc/master.m3u8":
            return httpx.Response(403)
        return with_poster(path, attempt)

    h = Harness(tmp_path, script)
    assert await h.run(JOB) is not DownloadOutcome.COMPLETED
    assert not any(r.startswith("/posters/") for r in h.requests)
