"""Разбор HLS-плейлистов: лучший вариант из мастера, аудио-дорожка и план запросов за сегментами.

Плейлисты чужие, поэтому разбор простой и ограниченный: построчно, без регулярных выражений с
вложенными повторами, с потолком на число строк и сегментов. Относительные адреса приводятся к
абсолютным относительно адреса самого плейлиста. Шифрованные потоки (`EXT-X-KEY` не `NONE`) не
поддерживаются: их нельзя собрать простой склейкой байт, и мы их не обходим.

Две формы потока:
- простая (мок): сегменты это отдельные файлы, дорожка получается их склейкой подряд;
- fMP4 с диапазонами (настоящий сайт): `EXT-X-MAP` (начальный сегмент) и `EXT-X-BYTERANGE`,
  «сегменты» это куски одного большого файла. Подряд идущие куски с одним адресом объединяются
  в крупные запросы, чтобы не слать по запросу на каждые четыре секунды видео. Звук лежит
  отдельной дорожкой (`EXT-X-MEDIA TYPE=AUDIO`), её склеивают с видео локально.
"""

import re
from dataclasses import dataclass, field
from urllib.parse import urljoin

MAX_PLAYLIST_LINES = 200_000
MAX_SEGMENTS = 100_000
DEFAULT_BLOCK_BYTES = 8 * 1024 * 1024  # крупнее запрос не делаем: ошибка не стоит целого файла

_ATTRS = re.compile(r'([A-Z0-9-]{1,40})=("[^"]{0,2000}"|[^,"]{0,500})')
_RESOLUTION = re.compile(r"^(\d{1,5})x(\d{1,5})$")
_BYTERANGE = re.compile(r"^(\d{1,15})(?:@(\d{1,15}))?$")


class PlaylistError(Exception):
    """Плейлист нельзя разобрать или он не поддерживается."""


@dataclass(frozen=True)
class Variant:
    url: str
    bandwidth: int
    pixels: int  # ширина * высота; 0, если разрешение не указано
    height: int = 0  # высота кадра; 0, если разрешение не указано
    audio_group: str | None = None


@dataclass(frozen=True)
class AudioTrack:
    url: str
    group: str
    default: bool
    language: str | None


@dataclass(frozen=True)
class Master:
    variants: list[Variant]
    audio: list[AudioTrack] = field(default_factory=list)


@dataclass(frozen=True)
class Piece:
    """Кусок дорожки: адрес и диапазон байт. `start` и `length` равны None, если файл целиком."""

    url: str
    start: int | None = None
    length: int | None = None


@dataclass(frozen=True)
class MediaPlaylist:
    init: Piece | None  # начальный сегмент (EXT-X-MAP), если есть
    pieces: list[Piece]


@dataclass(frozen=True)
class Fetch:
    """Один запрос за частью дорожки: диапазон `[start, end]` включительно или файл целиком."""

    url: str
    start: int | None = None
    end: int | None = None

    @property
    def expected(self) -> int | None:
        return None if self.start is None or self.end is None else self.end - self.start + 1


def _lines(text: str) -> list[str]:
    lines = [line.strip() for line in text.splitlines()]
    if len(lines) > MAX_PLAYLIST_LINES:
        raise PlaylistError("the playlist has too many lines")
    if not lines or lines[0] != "#EXTM3U":
        raise PlaylistError("not an HLS playlist")
    return lines


def _attributes(line: str) -> dict[str, str]:
    return {key: value.strip('"') for key, value in _ATTRS.findall(line)}


def _byterange(value: str, previous_end: int | None) -> tuple[int, int]:
    """(начало, длина) из `длина[@начало]`; без начала кусок идёт сразу за предыдущим."""
    match = _BYTERANGE.match(value.strip())
    if match is None:
        raise PlaylistError("a malformed byte range")
    length = int(match.group(1))
    if match.group(2) is not None:
        start = int(match.group(2))
    elif previous_end is not None:
        start = previous_end
    else:
        raise PlaylistError("a byte range without an offset has nothing to follow")
    if length <= 0:
        raise PlaylistError("an empty byte range")
    return start, length


def parse_master_full(text: str, base_url: str) -> Master:
    """Варианты видео и аудио-дорожки мастер-плейлиста. Субтитры не нужны и пропускаются."""
    variants: list[Variant] = []
    audio: list[AudioTrack] = []
    lines = _lines(text)
    for index, line in enumerate(lines):
        if line.startswith("#EXT-X-MEDIA:"):
            attrs = _attributes(line.split(":", 1)[1])
            if attrs.get("TYPE") == "AUDIO" and attrs.get("URI"):
                audio.append(
                    AudioTrack(
                        url=urljoin(base_url, attrs["URI"]),
                        group=attrs.get("GROUP-ID", ""),
                        default=attrs.get("DEFAULT", "NO") == "YES",
                        language=attrs.get("LANGUAGE"),
                    )
                )
            continue
        if not line.startswith("#EXT-X-STREAM-INF:"):
            continue
        attrs = _attributes(line.split(":", 1)[1])
        # адрес варианта это следующая строка, не комментарий и не тег
        target = next((s for s in lines[index + 1 :] if s and not s.startswith("#")), None)
        if target is None:
            raise PlaylistError("a variant without an address")
        bandwidth = int(attrs["BANDWIDTH"]) if attrs.get("BANDWIDTH", "").isdigit() else 0
        match = _RESOLUTION.match(attrs.get("RESOLUTION", ""))
        width, height = (int(match.group(1)), int(match.group(2))) if match else (0, 0)
        variants.append(
            Variant(
                urljoin(base_url, target), bandwidth, width * height, height, attrs.get("AUDIO")
            )
        )
    return Master(variants, audio)


def parse_master(text: str, base_url: str) -> list[Variant]:
    return parse_master_full(text, base_url).variants


def best_variant(variants: list[Variant], max_height: int | None = None) -> Variant:
    """Лучшее качество по числу пикселей, затем по пропускной способности (порядок не важен).

    С потолком `max_height` берётся лучшее из подходящих по высоте; если все выше потолка, то
    самое низкое из них (лучше скачать меньшее, чем ничего). Варианты без разрешения считаются
    подходящими.
    """
    if not variants:
        raise PlaylistError("the master playlist has no video variants")
    pool = variants
    if max_height is not None:
        fitting = [v for v in variants if v.height <= max_height]
        pool = fitting or [min(variants, key=lambda v: (v.pixels, v.bandwidth))]
    return max(pool, key=lambda v: (v.pixels, v.bandwidth))


def choose_audio(master: Master, variant: Variant) -> AudioTrack | None:
    """Аудио-дорожка группы варианта: основная (DEFAULT=YES), иначе первая. Нет группы: None."""
    if variant.audio_group is None:
        return None
    tracks = [t for t in master.audio if t.group == variant.audio_group]
    if not tracks:
        return None
    return next((t for t in tracks if t.default), tracks[0])


def parse_media_playlist(text: str, base_url: str) -> MediaPlaylist:
    """Начальный сегмент и куски дорожки по порядку. Пустой плейлист и шифрование это ошибка."""
    init: Piece | None = None
    pieces: list[Piece] = []
    pending: str | None = None  # EXT-X-BYTERANGE, ожидающий адреса
    ends: dict[str, int] = {}  # адрес -> конец предыдущего диапазона (для диапазона без начала)
    for line in _lines(text):
        if line.startswith("#EXT-X-KEY:"):
            if _attributes(line.split(":", 1)[1]).get("METHOD", "NONE") != "NONE":
                raise PlaylistError("encrypted streams are not supported")
        elif line.startswith("#EXT-X-MAP:"):
            attrs = _attributes(line.split(":", 1)[1])
            if "URI" not in attrs:
                raise PlaylistError("a map without an address")
            url = urljoin(base_url, attrs["URI"])
            if "BYTERANGE" in attrs:
                start, length = _byterange(attrs["BYTERANGE"], None)
                init = Piece(url, start, length)
                ends[url] = start + length
            else:
                init = Piece(url)
        elif line.startswith("#EXT-X-BYTERANGE:"):
            pending = line.split(":", 1)[1]
        elif line and not line.startswith("#"):
            url = urljoin(base_url, line)
            if pending is None:
                pieces.append(Piece(url))
            else:
                start, length = _byterange(pending, ends.get(url))
                pieces.append(Piece(url, start, length))
                ends[url] = start + length
                pending = None
            if len(pieces) > MAX_SEGMENTS:
                raise PlaylistError("the playlist has too many segments")
    if not pieces:
        raise PlaylistError("the media playlist has no segments")
    return MediaPlaylist(init, pieces)


def parse_media(text: str, base_url: str) -> list[str]:
    """Адреса кусков по порядку (для простой формы потока)."""
    return [piece.url for piece in parse_media_playlist(text, base_url).pieces]


def plan_fetches(playlist: MediaPlaylist, block_bytes: int = DEFAULT_BLOCK_BYTES) -> list[Fetch]:
    """Запросы за дорожкой по порядку: начальный сегмент, затем куски.

    Подряд идущие куски одного адреса без дыр объединяются в запрос не больше `block_bytes`
    (начальный сегмент тоже, если следующий кусок идёт вплотную по тому же адресу).
    Кусок без диапазона это отдельный запрос за файлом целиком. Начальный сегмент стоит
    первым, порядок байт в итоговом файле сохраняется.
    """
    fetches: list[Fetch] = []
    pieces = list(playlist.pieces)
    if playlist.init is not None:
        pieces.insert(0, playlist.init)
    for piece in pieces:
        if piece.start is None or piece.length is None:
            fetches.append(Fetch(piece.url))
            continue
        end = piece.start + piece.length - 1
        last = fetches[-1] if fetches else None
        if (
            last is not None
            and last.url == piece.url
            and last.end is not None
            and last.start is not None
            and last.end + 1 == piece.start
            and end - last.start + 1 <= block_bytes
        ):
            fetches[-1] = Fetch(piece.url, last.start, end)
        else:
            fetches.append(Fetch(piece.url, piece.start, end))
    return fetches


__all__ = [
    "DEFAULT_BLOCK_BYTES",
    "MAX_SEGMENTS",
    "AudioTrack",
    "Fetch",
    "Master",
    "MediaPlaylist",
    "Piece",
    "PlaylistError",
    "Variant",
    "best_variant",
    "choose_audio",
    "parse_master",
    "parse_master_full",
    "parse_media",
    "parse_media_playlist",
    "plan_fetches",
]
