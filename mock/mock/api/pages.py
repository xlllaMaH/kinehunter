"""HTML-страница видео: og-теги и JSON со ссылкой на файл (формат, который разбирает агент)."""

import json
from html import escape

from mock.domain.catalog import Entry, Outcome

MIME_TYPE = "video/mp4"


def file_url(base_url: str, video_id: int) -> str:
    return f"{base_url.rstrip('/')}/media/{video_id}/video.mp4"


def _json_for_script(data: dict[str, object]) -> str:
    """JSON, безопасный для вставки в <script>: без <, > и & (не закрыть тег названием)."""
    text = json.dumps(data, ensure_ascii=True)
    return text.replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")


def render_page(entry: Entry, base_url: str) -> str:
    has_file = entry.outcome is Outcome.FOUND
    data: dict[str, object] = {
        "id": entry.video_id,
        "title": entry.title,
        "file_url": file_url(base_url, entry.video_id) if has_file else None,
        "mime": MIME_TYPE if has_file else None,
        "size": entry.size if has_file else None,
    }
    title = escape(entry.title, quote=True)
    page_url = escape(f"{base_url.rstrip('/')}/{entry.video_id}", quote=True)
    return (
        "<!doctype html>\n"
        '<html lang="ru"><head><meta charset="utf-8">\n'
        f"<title>{title}</title>\n"
        f'<meta property="og:title" content="{title}">\n'
        '<meta property="og:type" content="video.other">\n'
        f'<meta property="og:url" content="{page_url}">\n'
        "</head><body>\n"
        f"<h1>{title}</h1>\n"
        f'<script type="application/json" id="video-data">{_json_for_script(data)}</script>\n'
        "</body></html>\n"
    )
