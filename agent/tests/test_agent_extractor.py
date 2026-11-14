import time

import pytest
from agent.extractor import (
    MAX_TITLE_CHARS,
    MAX_URL_CHARS,
    PageInfo,
    extract_manifest_url,
    extract_page,
    extract_title,
)

UUID = "50f6f033-8fc8-abd6-0000-000000000010"
PAGE_URL = "http://mock:8001/NnseWkM9su4GypgHDgJ7Eo"

KINESCOPE_LIKE = f"""<!doctype html>
<html lang="ru"><head><meta charset="utf-8">
<title>(SLIN-13) Вебинар по теме «Принципы работы»</title>
<meta name="twitter:card" content="player">
<meta name="twitter:title" content="(SLIN-13) Вебинар по теме «Принципы работы»">
<meta name="twitter:player" content="http://mock:8001/embed/{UUID}">
<link rel="alternate" type="application/vnd.apple.mpegurl" href="http://mock:8001/{UUID}/master.m3u8">
</head><body></body></html>
"""


# --- название -------------------------------------------------------------------------------


def test_the_title_comes_from_the_title_tag() -> None:
    assert extract_title(KINESCOPE_LIKE) == "(SLIN-13) Вебинар по теме «Принципы работы»"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("<title>Урок 1</title>", "Урок 1"),
        ("<TITLE>Upper</TITLE>", "Upper"),
        ("<title lang='ru'>With attrs</title>", "With attrs"),
        ("<title>  spaced \n\t out  </title>", "spaced out"),
        ("<title>a &amp; b &lt;c&gt; &quot;d&quot;</title>", 'a & b <c> "d"'),
        ("<title>&#1050;&#1086;&#1076;</title>", "Код"),
        ("<title>日本語 🎬</title>", "日本語 🎬"),
        ("<title>Line1\nLine2</title>", "Line1 Line2"),
        ("<title>x</title><title>second</title>", "x"),
    ],
)
def test_title_normalisation(raw: str, expected: str) -> None:
    assert extract_title(raw) == expected


@pytest.mark.parametrize("page", ["", "no tags at all", "<title></title>", "<title>   </title>"])
def test_a_missing_or_empty_title_is_none(page: str) -> None:
    assert extract_title(page) is None


def test_an_empty_title_falls_back_to_the_meta_title() -> None:
    page = '<title> </title><meta name="twitter:title" content="From meta">'
    assert extract_title(page) == "From meta"


def test_without_a_title_tag_the_og_title_is_used() -> None:
    assert extract_title('<meta property="og:title" content="OG name &amp; co">') == "OG name & co"


def test_the_title_is_cut_to_what_the_protocol_accepts() -> None:
    title = extract_title(f"<title>{'я' * 5000}</title>")
    assert title is not None and len(title) == MAX_TITLE_CHARS


def test_an_unclosed_title_is_not_a_title() -> None:
    assert extract_title("<title>never closed " + "x" * 20000) is None


def test_html_in_the_title_is_kept_as_text_not_interpreted() -> None:
    assert extract_title("<title>&lt;script&gt;alert(1)&lt;/script&gt;</title>") == (
        "<script>alert(1)</script>"
    )


# --- манифест -------------------------------------------------------------------------------


def test_the_manifest_link_is_found_in_the_markup() -> None:
    assert extract_manifest_url(KINESCOPE_LIKE, PAGE_URL) == f"http://mock:8001/{UUID}/master.m3u8"


@pytest.mark.parametrize(
    ("snippet", "expected"),
    [
        (f'"src":"http://mock:8001/{UUID}/master.m3u8"', f"http://mock:8001/{UUID}/master.m3u8"),
        (f"href='/{UUID}/master.m3u8'", f"http://mock:8001/{UUID}/master.m3u8"),
        (f"{UUID}/master.m3u8", f"http://mock:8001/{UUID}/master.m3u8"),
        (f"https://mock:8001/{UUID}/master.m3u8?seek=1", f"https://mock:8001/{UUID}/master.m3u8"),
        (
            f"http://mock:8001/{UUID.upper()}/master.m3u8",
            f"http://mock:8001/{UUID.upper()}/master.m3u8",
        ),
        (
            f"href=&quot;http://mock:8001/{UUID}/master.m3u8&quot;",
            f"http://mock:8001/{UUID}/master.m3u8",
        ),
    ],
)
def test_manifest_link_forms(snippet: str, expected: str) -> None:
    assert extract_manifest_url(snippet, PAGE_URL) == expected


def test_the_embed_link_is_not_a_manifest() -> None:
    assert extract_manifest_url(f'content="http://mock:8001/embed/{UUID}"', PAGE_URL) is None


@pytest.mark.parametrize(
    "page",
    ["", "nothing here", "master.m3u8", "/not-a-uuid/master.m3u8", f"/{UUID}/media.m3u8"],
)
def test_no_manifest_link_is_none(page: str) -> None:
    assert extract_manifest_url(page, PAGE_URL) is None


def test_the_first_manifest_wins() -> None:
    other = "11111111-2222-3333-4444-555555555555"
    page = f"http://mock:8001/{UUID}/master.m3u8 http://mock:8001/{other}/master.m3u8"
    assert extract_manifest_url(page, PAGE_URL) == f"http://mock:8001/{UUID}/master.m3u8"


def test_an_absurdly_long_link_is_dropped() -> None:
    page = f"http://mock:8001/{'a' * (MAX_URL_CHARS + 10)}/{UUID}/master.m3u8"
    assert extract_manifest_url(page, PAGE_URL) is None


def test_the_link_to_another_host_is_returned_for_the_client_to_judge() -> None:
    # решение «можно ли туда идти» принадлежит клиенту цели (ALLOWED_TARGET_HOSTS), а не разбору
    page = f"https://cdn.example/{UUID}/master.m3u8"
    assert extract_manifest_url(page, PAGE_URL) == f"https://cdn.example/{UUID}/master.m3u8"


# --- вместе, устойчивость -------------------------------------------------------------------


def test_extract_page_returns_both() -> None:
    info = extract_page(KINESCOPE_LIKE, PAGE_URL)
    assert info == PageInfo(
        "(SLIN-13) Вебинар по теме «Принципы работы»", f"http://mock:8001/{UUID}/master.m3u8"
    )


def test_a_page_without_a_stream_still_gives_its_title() -> None:
    assert extract_page("<title>Only title</title>", PAGE_URL) == PageInfo("Only title", None)


def test_garbage_never_raises() -> None:
    for page in ("\x00" * 100, "<" * 5000, "<title" * 2000, "&" * 5000, "￾" * 100):
        extract_page(page, PAGE_URL)


HOSTILE = {
    "open-brackets": lambda: "<title>" + "<" * 200_000,
    "many-metas": lambda: "<meta " * 40_000,
    "huge-title": lambda: "<title>" + "a" * 200_000,
    "repeated-master": lambda: UUID + "/master" * 30_000,
    "repeated-scheme": lambda: "http://" * 30_000,
    "repeated-slashes": lambda: "/" * 200_000 + UUID,
}


@pytest.mark.parametrize("name", list(HOSTILE))
def test_hostile_pages_are_parsed_in_linear_time(name: str) -> None:
    page = HOSTILE[
        name
    ]()  # страница собирается здесь: огромный параметр ломает имя теста на Windows
    started = time.perf_counter()
    extract_page(page, PAGE_URL)
    assert time.perf_counter() - started < 1.0


def test_a_page_on_the_real_host_gives_an_absolute_manifest_link() -> None:
    # после 308 страница живёт на коротком адресе kinescope.io/{slug}; ссылка в разметке абсолютная
    real_uuid = "581c9f06-99b6-4506-be1b-d1af9a1c86ad"
    page = (
        "<html><head><title>Тест: пример</title></head><body>"
        f'<script>var s = "https://kinescope.io/{real_uuid}/master.m3u8";</script></body></html>'
    )
    info = extract_page(page, "https://kinescope.io/aBcDeFgHiJkLmNoPqRsTuV")
    assert info.title == "Тест: пример"
    assert info.manifest_url == f"https://kinescope.io/{real_uuid}/master.m3u8"
