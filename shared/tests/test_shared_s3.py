"""Подпись S3 (SigV4): примеры из документации AWS и свойства ссылки."""

from datetime import UTC, datetime
from urllib.parse import parse_qs, urlsplit

import pytest
from shared.s3 import EMPTY_SHA256, S3Config, _signature, presign_get, sign_headers

AWS_SECRET = "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY"


def test_aws_presigned_get_example() -> None:
    # Пример «Authenticating Requests: Using Query Parameters» из документации AWS S3
    signature, signed, scope = _signature(
        AWS_SECRET,
        method="GET",
        path="/test.txt",
        query={
            "X-Amz-Algorithm": "AWS4-HMAC-SHA256",
            "X-Amz-Credential": "AKIAIOSFODNN7EXAMPLE/20130524/us-east-1/s3/aws4_request",
            "X-Amz-Date": "20130524T000000Z",
            "X-Amz-Expires": "86400",
            "X-Amz-SignedHeaders": "host",
        },
        headers={"host": "examplebucket.s3.amazonaws.com"},
        payload_hash="UNSIGNED-PAYLOAD",
        moment=datetime(2013, 5, 24, tzinfo=UTC),
        region="us-east-1",
        service="s3",
    )
    assert signature == "aeeed9bbccd4d02ee5c0109b86d86835f995330da4c265957d157751f604d404"
    assert signed == "host"
    assert scope == "20130524/us-east-1/s3/aws4_request"


def test_aws_get_vanilla_example() -> None:
    # Набор тестов подписи AWS «get-vanilla»
    signature, signed, _ = _signature(
        "wJalrXUtnFEMI/K7MDENG+bPxRfiCYEXAMPLEKEY",
        method="GET",
        path="/",
        query={},
        headers={"Host": "example.amazonaws.com", "X-Amz-Date": "20150830T123600Z"},
        payload_hash=EMPTY_SHA256,
        moment=datetime(2015, 8, 30, 12, 36, tzinfo=UTC),
        region="us-east-1",
        service="service",
    )
    assert signature == "5fa00fa31553b73ebf1942676e86291e8372ff2a2260956d9b8aae1d763fbf31"
    assert signed == "host;x-amz-date"


CFG = S3Config(
    endpoint="https://proxy:8443/s3",
    bucket="videos",
    access_key="GKabc",
    secret_key="s3cret",
    sign_host="garage:3900",
)
NOW = datetime(2026, 11, 18, 12, 0, tzinfo=UTC)


def test_presign_signs_path_without_prefix_and_fixed_host() -> None:
    url = presign_get(CFG, "123/video.mp4", expires=600, now=NOW)
    parts = urlsplit(url)
    # относительный путь: ни схемы, ни префикса /s3 (его добавит страница, отрежет nginx)
    assert parts.scheme == "" and parts.netloc == ""
    assert parts.path == "/videos/123/video.mp4"
    query = parse_qs(parts.query)
    assert query["X-Amz-Expires"] == ["600"]
    assert query["X-Amz-SignedHeaders"] == ["host"]
    assert query["X-Amz-Credential"] == ["GKabc/20261118/garage/s3/aws4_request"]
    assert len(query["X-Amz-Signature"][0]) == 64
    # подпись зависит от подписываемого Host
    other = S3Config(**{**CFG.__dict__, "sign_host": "other:1"})
    assert presign_get(other, "123/video.mp4", expires=600, now=NOW) != url


def test_presign_rejects_bad_expiry() -> None:
    for bad in (0, 7 * 24 * 3600 + 1):
        with pytest.raises(ValueError):
            presign_get(CFG, "1/video.mp4", expires=bad)


def test_secret_not_in_repr() -> None:
    assert "s3cret" not in repr(CFG)


def test_sign_headers_has_authorization_and_no_host() -> None:
    headers = sign_headers(CFG, "PUT", CFG.object_path("1/video.mp4"), now=NOW)
    assert "host" not in headers
    assert headers["x-amz-date"] == "20261118T120000Z"
    assert headers["authorization"].startswith(
        "AWS4-HMAC-SHA256 Credential=GKabc/20261118/garage/s3/"
    )
    assert "s3cret" not in " ".join(headers.values())


def test_object_path_quotes_key() -> None:
    assert CFG.object_path("a b/ü.mp4") == "/videos/a%20b/%C3%BC.mp4"
