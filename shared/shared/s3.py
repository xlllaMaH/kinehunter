"""Подпись запросов к S3 (AWS Signature Version 4) без сторонних библиотек.

Нужна двум местам: агент подписывает заливку видео в хранилище (Garage), координатор выдаёт
браузеру presigned URL. Внешняя библиотека (aioboto3) не подключена намеренно: нам хватает PUT,
multipart, HEAD и подписи ссылки, а boto-стек тянет за собой десяток пакетов, которые ещё и
ставятся по SSH на чужие серверы. Подпись сверена с примерами из документации AWS (тесты) и с
живым Garage.

Адрес и подпись разделены. `endpoint` это куда идти сетью (может иметь префикс пути `/s3`, если
перед хранилищем стоит nginx), а подписывается путь без префикса и заголовок Host хранилища
(`sign_host`): nginx отрезает префикс и ставит этот Host, поэтому подпись сходится.
"""

from __future__ import annotations

import hashlib
import hmac
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from urllib.parse import quote, urlsplit

ALGORITHM = "AWS4-HMAC-SHA256"
UNSIGNED_PAYLOAD = "UNSIGNED-PAYLOAD"
EMPTY_SHA256 = hashlib.sha256(b"").hexdigest()


@dataclass(frozen=True)
class S3Config:
    """Куда и с каким ключом ходить. Секрет не попадает в repr и логи."""

    endpoint: str  # http://garage:3900 или https://proxy:8443/s3
    bucket: str
    access_key: str
    secret_key: str = field(repr=False)
    region: str = "garage"
    # Какой Host подписывать; по умолчанию хост из endpoint
    sign_host: str | None = None

    @property
    def base(self) -> str:
        return self.endpoint.rstrip("/")

    @property
    def host(self) -> str:
        return self.sign_host or urlsplit(self.endpoint).netloc

    def object_path(self, key: str) -> str:
        """Подписываемый путь объекта (без префикса endpoint)."""
        return f"/{self.bucket}/{quote(key, safe='/-_.~')}"

    def url(self, path: str, query: Mapping[str, str] | None = None) -> str:
        """Полный адрес для запроса: endpoint + подписанный путь + строка запроса."""
        qs = canonical_query(query or {})
        return f"{self.base}{path}" + (f"?{qs}" if qs else "")


def _hmac(key: bytes, message: str) -> bytes:
    return hmac.new(key, message.encode(), hashlib.sha256).digest()


def signing_key(secret: str, date: str, region: str, service: str) -> bytes:
    key = _hmac(("AWS4" + secret).encode(), date)
    for part in (region, service, "aws4_request"):
        key = _hmac(key, part)
    return key


def canonical_query(query: Mapping[str, str]) -> str:
    pairs = sorted((quote(k, safe="-_.~"), quote(v, safe="-_.~")) for k, v in query.items())
    return "&".join(f"{k}={v}" for k, v in pairs)


def _signature(
    secret: str,
    *,
    method: str,
    path: str,
    query: Mapping[str, str],
    headers: Mapping[str, str],
    payload_hash: str,
    moment: datetime,
    region: str,
    service: str,
) -> tuple[str, str, str]:
    """Возвращает (подпись, подписанные заголовки через `;`, область действия)."""
    amz_date = moment.strftime("%Y%m%dT%H%M%SZ")
    date = amz_date[:8]
    names = sorted(h.lower() for h in headers)
    lowered = {k.lower(): " ".join(v.split()) for k, v in headers.items()}
    canonical = "\n".join(
        [
            method,
            path,
            canonical_query(query),
            "".join(f"{n}:{lowered[n]}\n" for n in names),
            ";".join(names),
            payload_hash,
        ]
    )
    scope = f"{date}/{region}/{service}/aws4_request"
    to_sign = "\n".join(
        [ALGORITHM, amz_date, scope, hashlib.sha256(canonical.encode()).hexdigest()]
    )
    key = signing_key(secret, date, region, service)
    return hmac.new(key, to_sign.encode(), hashlib.sha256).hexdigest(), ";".join(names), scope


def sign_headers(
    cfg: S3Config,
    method: str,
    path: str,
    *,
    query: Mapping[str, str] | None = None,
    payload_hash: str = UNSIGNED_PAYLOAD,
    extra_headers: Mapping[str, str] | None = None,
    now: datetime | None = None,
) -> dict[str, str]:
    """Заголовки запроса с подписью (Authorization). Host в них не входит: его ставит клиент
    HTTP по адресу, а подписанное значение (`cfg.host`) должно совпасть с тем, что увидит Garage."""
    moment = now or datetime.now(UTC)
    headers = {
        "host": cfg.host,
        "x-amz-content-sha256": payload_hash,
        "x-amz-date": moment.strftime("%Y%m%dT%H%M%SZ"),
        **{k.lower(): v for k, v in (extra_headers or {}).items()},
    }
    signature, signed, scope = _signature(
        cfg.secret_key,
        method=method,
        path=path,
        query=query or {},
        headers=headers,
        payload_hash=payload_hash,
        moment=moment,
        region=cfg.region,
        service="s3",
    )
    out = {k: v for k, v in headers.items() if k != "host"}
    out["authorization"] = (
        f"{ALGORITHM} Credential={cfg.access_key}/{scope}, SignedHeaders={signed}, "
        f"Signature={signature}"
    )
    return out


def presign_get(
    cfg: S3Config,
    key: str,
    *,
    expires: int = 3600,
    now: datetime | None = None,
    response_headers: Mapping[str, str] | None = None,
) -> str:
    """Временная ссылка на чтение объекта: путь и строка запроса (без endpoint).

    Браузер разрешает её относительно своего адреса, а nginx отрезает префикс и ставит Host.
    """
    if not 1 <= expires <= 7 * 24 * 3600:
        raise ValueError("expires must be between 1 s and 7 days")
    moment = now or datetime.now(UTC)
    amz_date = moment.strftime("%Y%m%dT%H%M%SZ")
    scope = f"{amz_date[:8]}/{cfg.region}/s3/aws4_request"
    query = {
        "X-Amz-Algorithm": ALGORITHM,
        "X-Amz-Credential": f"{cfg.access_key}/{scope}",
        "X-Amz-Date": amz_date,
        "X-Amz-Expires": str(expires),
        "X-Amz-SignedHeaders": "host",
        **(response_headers or {}),
    }
    path = cfg.object_path(key)
    signature, _, _ = _signature(
        cfg.secret_key,
        method="GET",
        path=path,
        query=query,
        headers={"host": cfg.host},
        payload_hash=UNSIGNED_PAYLOAD,
        moment=moment,
        region=cfg.region,
        service="s3",
    )
    return f"{path}?{canonical_query(query)}&X-Amz-Signature={signature}"
