"""HTML-страница видео в форме настоящего Kinescope: название и мета-теги, ссылка на манифест.

У настоящей страницы есть обычный `<title>`, теги `twitter:*` (постер, адрес плеера) и адрес
манифеста по uuid. Агент берёт название из `<title>` и адрес манифеста из ссылки. У видео без
файла ссылки на манифест нет.
"""

from html import escape

from mock.domain.catalog import Entry, Outcome
from mock.domain.ids import uuid_for


def manifest_url(base_url: str, seed: int, video_id: int) -> str:
    return f"{base_url.rstrip('/')}/{uuid_for(seed, video_id)}/master.m3u8"


def render_page(entry: Entry, base_url: str, seed: int) -> str:
    base = base_url.rstrip("/")
    key = uuid_for(seed, entry.video_id)
    title = escape(entry.title, quote=True)
    player = escape(f"{base}/embed/{key}", quote=True)
    poster = escape(f"{base}/posters/{key}/poster.jpg", quote=True)
    description = escape(f'Watch "{entry.title}"', quote=True)
    link = ""
    if entry.outcome is Outcome.FOUND:
        href = escape(manifest_url(base_url, seed, entry.video_id), quote=True)
        link = f'<link rel="alternate" type="application/vnd.apple.mpegurl" href="{href}">\n'
    return (
        "<!doctype html>\n"
        '<html lang="ru"><head><meta charset="utf-8">\n'
        f"<title>{title}</title>\n"
        '<meta name="twitter:card" content="player">\n'
        f'<meta name="twitter:title" content="{title}">\n'
        f'<meta name="twitter:description" content="{description}">\n'
        f'<meta name="twitter:image" content="{poster}">\n'
        f'<meta name="twitter:url" content="{player}">\n'
        f'<meta name="twitter:player" content="{player}">\n'
        '<meta name="twitter:player:width" content="1920">\n'
        '<meta name="twitter:player:height" content="1080">\n'
        f"{link}"
        "</head><body>\n"
        f"<h1>{title}</h1>\n"
        "</body></html>\n"
    )
