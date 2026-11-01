"""Разбор HLS-плейлистов: лучший вариант из мастера и список сегментов из медиаплейлиста.

Плейлисты чужие, поэтому разбор простой и ограниченный: построчно, без регулярных выражений с
вложенными повторами, с потолком на число строк и сегментов. Относительные адреса приводятся к
абсолютным относительно адреса самого плейлиста. Шифрованные потоки (`EXT-X-KEY` не `NONE`) не
поддерживаются: их нельзя собрать простой склейкой байт, и мы их не обходим.
"""

import re
from dataclasses import dataclass
from urllib.parse import urljoin

MAX_PLAYLIST_LINES = 200_000
MAX_SEGMENTS = 100_000

_ATTRS = re.compile(r'([A-Z0-9-]{1,40})=("[^"]{0,500}"|[^,"]{0,500})')
_RESOLUTION = re.compile(r"^(\d{1,5})x(\d{1,5})$")


class PlaylistError(Exception):
    """Плейлист нельзя разобрать или он не поддерживается."""


@dataclass(frozen=True)
class Variant:
    url: str
    bandwidth: int
    pixels: int  # ширина * высота; 0, если разрешение не указано


def _lines(text: str) -> list[str]:
    lines = [line.strip() for line in text.splitlines()]
    if len(lines) > MAX_PLAYLIST_LINES:
        raise PlaylistError("the playlist has too many lines")
    if not lines or lines[0] != "#EXTM3U":
        raise PlaylistError("not an HLS playlist")
    return lines


def _attributes(line: str) -> dict[str, str]:
    return {key: value.strip('"') for key, value in _ATTRS.findall(line)}


def parse_master(text: str, base_url: str) -> list[Variant]:
    """Варианты видео из мастер-плейлиста. Отдельные группы аудио и субтитров не считаются."""
    variants: list[Variant] = []
    lines = _lines(text)
    for index, line in enumerate(lines):
        if not line.startswith("#EXT-X-STREAM-INF:"):
            continue
        attrs = _attributes(line.split(":", 1)[1])
        # адрес варианта это следующая строка, не комментарий и не тег
        target = next((s for s in lines[index + 1 :] if s and not s.startswith("#")), None)
        if target is None:
            raise PlaylistError("a variant without an address")
        bandwidth = int(attrs["BANDWIDTH"]) if attrs.get("BANDWIDTH", "").isdigit() else 0
        match = _RESOLUTION.match(attrs.get("RESOLUTION", ""))
        pixels = int(match.group(1)) * int(match.group(2)) if match else 0
        variants.append(Variant(urljoin(base_url, target), bandwidth, pixels))
    return variants


def best_variant(variants: list[Variant]) -> Variant:
    """Лучшее качество: по числу пикселей, затем по пропускной способности (порядок не важен)."""
    if not variants:
        raise PlaylistError("the master playlist has no video variants")
    return max(variants, key=lambda v: (v.pixels, v.bandwidth))


def parse_media(text: str, base_url: str) -> list[str]:
    """Адреса сегментов по порядку. Пустой список и зашифрованный поток это ошибка."""
    segments: list[str] = []
    for line in _lines(text):
        if line.startswith("#EXT-X-KEY:"):
            if _attributes(line.split(":", 1)[1]).get("METHOD", "NONE") != "NONE":
                raise PlaylistError("encrypted streams are not supported")
        elif line and not line.startswith("#"):
            segments.append(urljoin(base_url, line))
            if len(segments) > MAX_SEGMENTS:
                raise PlaylistError("the playlist has too many segments")
    if not segments:
        raise PlaylistError("the media playlist has no segments")
    return segments


__all__ = [
    "MAX_SEGMENTS",
    "PlaylistError",
    "Variant",
    "best_variant",
    "parse_master",
    "parse_media",
]
