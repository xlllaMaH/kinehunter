"""HLS-плейлисты и сегменты мока в форме настоящего Kinescope.

Мастер-плейлист перечисляет варианты качества (не по порядку, как у настоящего сайта), у
каждого варианта свой медиаплейлист со списком сегментов. Сегменты лучшего варианта вместе дают
ровно тот детерминированный файл, который описывает `/_admin/expected`, поэтому эталонный sha256
остаётся прежним. Остальные варианты содержат другие байты (salt) и меньший размер.
"""

from dataclasses import dataclass

# Порядок в мастер-плейлисте намеренно не по возрастанию качества: разбор не должен полагаться
# на то, что лучший вариант первый или последний.
QUALITIES = (720, 360)
BEST_QUALITY = max(QUALITIES)

_RESOLUTIONS = {720: "1280x720", 360: "640x360"}
_CODECS = {720: "avc1.640028,mp4a.40.2", 360: "avc1.4D401E,mp4a.40.2"}
SEGMENT_MIME = "video/mp2t"
PLAYLIST_MIME = "application/vnd.apple.mpegurl"


@dataclass(frozen=True)
class Variant:
    quality: int
    size: int  # байт во всех сегментах варианта
    salt: str  # у лучшего варианта пустая: его байты это основной файл


def variant(quality: int, full_size: int, *, real_clip: bool = False) -> Variant | None:
    """Вариант качества или None, если такого нет. Лучший равен основному файлу по размеру.

    У настоящего ролика (11.03) все варианты это тот же файл: что бы ни выбрал агент, получится
    играбельный mp4.
    """
    if quality not in QUALITIES:
        return None
    if quality == BEST_QUALITY or real_clip:
        return Variant(quality, full_size, "")
    return Variant(quality, max(1, full_size * quality // BEST_QUALITY), f"q{quality}")


def segment_count(size: int, segment_bytes: int) -> int:
    return -(-size // segment_bytes)


def segment_bounds(size: int, segment_bytes: int, index: int) -> tuple[int, int] | None:
    """(смещение, длина) сегмента или None, если такого сегмента нет."""
    if not 0 <= index < segment_count(size, segment_bytes):
        return None
    offset = index * segment_bytes
    return offset, min(segment_bytes, size - offset)


def master_playlist() -> str:
    lines = ["#EXTM3U", "#EXT-X-VERSION:6", "#EXT-X-INDEPENDENT-SEGMENTS"]
    for quality in QUALITIES:
        bandwidth = quality * 1000  # условное число: важно, что у лучшего оно больше
        lines.append(
            f"#EXT-X-STREAM-INF:PROGRAM-ID=0,BANDWIDTH={bandwidth},"
            f'CODECS="{_CODECS[quality]}",RESOLUTION={_RESOLUTIONS[quality]},FRAME-RATE=25.000'
        )
        lines.append(f"media.m3u8?quality={quality}&type=video")
    return "\n".join(lines) + "\n"


def media_playlist(quality: int, size: int, segment_bytes: int, segment_seconds: float) -> str:
    lines = [
        "#EXTM3U",
        "#EXT-X-VERSION:6",
        f"#EXT-X-TARGETDURATION:{int(segment_seconds + 0.999)}",
        "#EXT-X-MEDIA-SEQUENCE:0",
        "#EXT-X-PLAYLIST-TYPE:VOD",
    ]
    for index in range(segment_count(size, segment_bytes)):
        lines.append(f"#EXTINF:{segment_seconds:.3f},")
        lines.append(f"seg/{quality}/{index}.ts")
    lines.append("#EXT-X-ENDLIST")
    return "\n".join(lines) + "\n"
