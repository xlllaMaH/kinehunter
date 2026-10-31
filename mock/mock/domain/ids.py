"""Короткий адрес (slug) и uuid видео по числовому id, как у настоящего Kinescope.

У Kinescope страница `kinescope.io/{id}` отвечает 308 на короткий адрес из 22 символов, а на
странице есть ссылка на манифест по uuid. Мок воспроизводит эту форму: оба идентификатора
получаются из числового id обратимо и детерминированно, поэтому хранить соответствие не нужно.
Значение состоит из 64 бит префикса (хеш от seed и вида идентификатора) и 64 бит id.
"""

import hashlib
import re
from uuid import UUID

MAX_VIDEO_ID = 2**63 - 1

_ALPHABET = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"  # base58
_SLUG_LENGTH = 22  # 58**22 больше 2**128
SLUG_PATTERN = re.compile(rf"[{_ALPHABET}]{{{_SLUG_LENGTH}}}", re.ASCII)
UUID_PATTERN = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.ASCII)


def _prefix(seed: int, kind: str) -> int:
    digest = hashlib.sha256(f"{seed}:{kind}".encode()).digest()
    return int.from_bytes(digest[:8], "big")


def _pack(seed: int, kind: str, video_id: int) -> int:
    if not 0 <= video_id <= MAX_VIDEO_ID:
        raise ValueError("video_id is out of range")
    return (_prefix(seed, kind) << 64) | video_id


def _unpack(seed: int, kind: str, value: int) -> int | None:
    if value >> 64 != _prefix(seed, kind):
        return None
    video_id = value & (2**64 - 1)
    return video_id if video_id <= MAX_VIDEO_ID else None


def slug_for(seed: int, video_id: int) -> str:
    value = _pack(seed, "slug", video_id)
    digits = []
    for _ in range(_SLUG_LENGTH):
        value, rest = divmod(value, 58)
        digits.append(_ALPHABET[rest])
    return "".join(reversed(digits))


def id_from_slug(seed: int, slug: str) -> int | None:
    """Числовой id по короткому адресу или None, если адрес не наш."""
    if SLUG_PATTERN.fullmatch(slug) is None:
        return None
    value = 0
    for char in slug:
        value = value * 58 + _ALPHABET.index(char)
    if value >= 2**128:
        return None
    return _unpack(seed, "slug", value)


def uuid_for(seed: int, video_id: int) -> str:
    return str(UUID(int=_pack(seed, "uuid", video_id)))


def id_from_uuid(seed: int, text: str) -> int | None:
    """Числовой id по uuid или None, если uuid не наш."""
    if UUID_PATTERN.fullmatch(text) is None:
        return None
    return _unpack(seed, "uuid", UUID(text).int)
