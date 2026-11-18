"""Разбор страницы видео: название и адрес HLS-манифеста.

Форма страницы совпадает с настоящим Kinescope: обычный `<title>`, теги `twitter:*` и ссылка
на `.../{uuid}/master.m3u8` (у настоящей страницы она лежит в разметке, у мока в `<link>`).
Страница чужая и может быть враждебной, поэтому разбор простой и ограниченный: регулярные
выражения без вложенных повторов (время линейно по размеру), вход уже обрезан клиентом цели,
название усекается до длины, которую принимает протокол, а лишнее не разбирается.
"""

import html
import re
from dataclasses import dataclass
from urllib.parse import urljoin

MAX_TITLE_CHARS = 2000  # столько принимает ItemResult.title
MAX_URL_CHARS = 2048  # столько принимают page_url и file_url

# Название ищется только в начале страницы: у настоящей страницы `<head>` занимает первые
# килобайты, а на враждебной странице это ограничивает работу регулярных выражений.
HEAD_LIMIT = 64 * 1024

_TITLE = re.compile(r"<title[^>]*>(.{0,8000}?)</title\s*>", re.IGNORECASE | re.DOTALL)
_META_TITLE = re.compile(
    r"<meta\s[^>]{0,300}?(?:name|property)\s*=\s*[\"'](?:twitter|og):title[\"'][^>]{0,300}?"
    r"content\s*=\s*[\"']([^\"']{0,8000})[\"']",
    re.IGNORECASE,
)
# Постер: `twitter:image` (у настоящего Kinescope и мока), запасной `og:image`; первый по приоритету
# имени, а не по порядку в странице. Атрибуты в тегах идут в любом порядке, поэтому на каждое имя
# два шаблона: имя перед содержимым и наоборот.


def _poster_patterns(prefix: str) -> tuple[re.Pattern[str], re.Pattern[str]]:
    name = rf"{prefix}:image(?::src)?"
    named_first = re.compile(
        rf"<meta\s[^>]{{0,300}}?(?:name|property)\s*=\s*[\"']{name}[\"'][^>]{{0,300}}?"
        r"content\s*=\s*[\"']([^\"']{1,2100})[\"']",
        re.IGNORECASE,
    )
    content_first = re.compile(
        r"<meta\s[^>]{0,300}?content\s*=\s*[\"']([^\"']{1,2100})[\"'][^>]{0,300}?"
        rf"(?:name|property)\s*=\s*[\"']{name}[\"']",
        re.IGNORECASE,
    )
    return named_first, content_first


_POSTER_PATTERNS = (*_poster_patterns("twitter"), *_poster_patterns("og"))
_UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
# Перед ссылкой не должно стоять продолжение пути: иначе слишком длинный адрес превратился бы
# в «найденную» ссылку на хосте страницы, которой в разметке нет.
_MANIFEST = re.compile(
    rf"(?<![\w/.:%-])(?:https?://[^\s\"'<>\\]{{1,300}}|/)?{_UUID}/master\.m3u8", re.IGNORECASE
)
_SPACES = re.compile(r"\s+")


@dataclass(frozen=True)
class PageInfo:
    title: str | None
    manifest_url: str | None
    poster_url: str | None = None


def _clean_title(raw: str) -> str | None:
    text = _SPACES.sub(" ", html.unescape(raw)).strip()
    return text[:MAX_TITLE_CHARS] if text else None


def extract_title(page: str) -> str | None:
    """Название из `<title>`; если его нет или оно пустое, из `twitter:title` или `og:title`."""
    head = page[:HEAD_LIMIT]
    for pattern in (_TITLE, _META_TITLE):
        match = pattern.search(head)
        if match and (title := _clean_title(match.group(1))):
            return title
    return None


def extract_manifest_url(page: str, page_url: str) -> str | None:
    """Адрес манифеста из страницы, приведённый к абсолютному относительно адреса страницы.

    Берётся первое подходящее совпадение; ссылка на `/embed/{uuid}` манифестом не считается.
    Слишком длинный адрес отбрасывается: обрезанная ссылка бесполезна и ломает схему протокола.
    """
    match = _MANIFEST.search(html.unescape(page))
    if match is None:
        return None
    url = urljoin(page_url, match.group(0))
    return url if len(url) <= MAX_URL_CHARS else None


def extract_poster_url(page: str, page_url: str) -> str | None:
    """Адрес постера из `twitter:image` или `og:image`, абсолютный относительно страницы.

    Принимается только http(s) (никаких `data:` и `javascript:`); слишком длинный адрес
    отбрасывается. Хост постера проверит клиент цели при скачивании.
    """
    head = html.unescape(page[:HEAD_LIMIT])
    for pattern in _POSTER_PATTERNS:
        match = pattern.search(head)
        if match is None:
            continue
        url = urljoin(page_url, match.group(1).strip())
        if url.lower().startswith(("http://", "https://")) and len(url) <= MAX_URL_CHARS:
            return url
    return None


def extract_page(page: str, page_url: str) -> PageInfo:
    return PageInfo(
        title=extract_title(page),
        manifest_url=extract_manifest_url(page, page_url),
        poster_url=extract_poster_url(page, page_url),
    )
