"""Помощники тестов мока: разбор плейлистов и страницы так, как это делает агент."""

import html
import re
from urllib.parse import urljoin, urlsplit

from fastapi.testclient import TestClient


def parse_master(text: str) -> list[dict[str, str]]:
    """Варианты мастер-плейлиста: атрибуты STREAM-INF и адрес медиаплейлиста."""
    lines = text.splitlines()
    result = []
    for i, line in enumerate(lines):
        if line.startswith("#EXT-X-STREAM-INF:"):
            attrs = dict(re.findall(r'([A-Z-]+)=("[^"]*"|[^,]*)', line.split(":", 1)[1]))
            result.append({**attrs, "URI": lines[i + 1]})
    return result


def best_variant(variants: list[dict[str, str]]) -> dict[str, str]:
    return max(variants, key=lambda v: int(v["BANDWIDTH"]))


def segment_uris(text: str) -> list[str]:
    return [line for line in text.splitlines() if line and not line.startswith("#")]


def download_best(client: TestClient, key: str) -> bytes:
    """Мастер, лучший вариант, медиаплейлист, сегменты по порядку: файл целиком."""
    master_url = f"/{key}/master.m3u8"
    master = client.get(master_url)
    assert master.status_code == 200
    media_url = urljoin(master_url, best_variant(parse_master(master.text))["URI"])
    media = client.get(media_url)
    assert media.status_code == 200
    parts = []
    for uri in segment_uris(media.text):
        response = client.get(urljoin(urlsplit(media_url).path, uri))
        assert response.status_code == 200
        parts.append(response.content)
    return b"".join(parts)


def page_title(page: str) -> str:
    match = re.search(r"<title>(.*?)</title>", page, re.DOTALL)
    assert match, "no <title> on the page"
    return html.unescape(match.group(1))


def manifest_link(page: str) -> str | None:
    """Адрес манифеста по uuid из страницы или None, если ссылки нет."""
    match = re.search(
        r"https?://[^\s\"']+/[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}/master\.m3u8", page
    )
    return html.unescape(match.group(0)) if match else None


def open_page(client: TestClient, video_id: int):  # type: ignore[no-untyped-def]
    """Страница по числовому адресу, с переходом по 308 на короткий адрес."""
    return client.get(f"/{video_id}", follow_redirects=True)
