"""Одноразовая настройка Garage (11.01). Запускается контейнером garage-init, можно повторно.

Что делает по админ-API Garage v2:
1. раскладка узла (один узел, зона dc1), если её ещё нет;
2. два ключа из окружения: агентский (чтение и запись) и читающий (для presigned URL координатора);
3. бакет (S3_BUCKET) с квотой S3_BUCKET_MAX_GB и права ключей на него.

Значения секретов не печатаются. Только стандартная библиотека: образ координатора её хватает.
"""

from __future__ import annotations

import json
import os
import sys
import time
import urllib.error
import urllib.request
from typing import Any


def env(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        sys.exit(f"garage-init: не задана переменная {name} (см. .env.example, make s3-env)")
    return value


ADMIN_URL = os.environ.get("GARAGE_ADMIN_URL", "http://garage:3903").rstrip("/")
TOKEN = env("GARAGE_ADMIN_TOKEN")
# Админ-API внутри сети: системный прокси (Windows, HTTP_PROXY) тут только мешает
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def say(text: str) -> None:
    print(text)  # noqa: T201


def call(method: str, path: str, body: dict[str, Any] | None = None, ok_404: bool = False) -> Any:
    request = urllib.request.Request(
        ADMIN_URL + path,
        method=method,
        data=None if body is None else json.dumps(body).encode(),
        headers={"Authorization": f"Bearer {TOKEN}", "Content-Type": "application/json"},
    )
    try:
        with _OPENER.open(request, timeout=15) as response:
            raw = response.read()
    except urllib.error.HTTPError as exc:
        if ok_404 and exc.code == 404:
            return None
        # Тело ответа Garage не содержит наших секретов, но обрезаем на всякий случай
        sys.exit(f"garage-init: {method} {path} -> {exc.code}: {exc.read().decode()[:300]}")
    return json.loads(raw) if raw else None


def wait_for_api() -> None:
    for _ in range(30):
        try:
            call("GET", "/v2/GetClusterStatus")
            return
        except (urllib.error.URLError, ConnectionError, TimeoutError):
            time.sleep(1)
    sys.exit("garage-init: админ-API Garage не отвечает")


def ensure_layout(capacity_bytes: int) -> None:
    status = call("GET", "/v2/GetClusterStatus")
    layout = status["layoutVersion"]
    if any(node.get("role") for node in status["nodes"]):
        say("раскладка узла уже есть")
        return
    node_id = status["nodes"][0]["id"]
    call(
        "POST",
        "/v2/UpdateClusterLayout",
        {"roles": [{"id": node_id, "zone": "dc1", "capacity": capacity_bytes, "tags": []}]},
    )
    call("POST", "/v2/ApplyClusterLayout", {"version": layout + 1})
    say("раскладка узла применена")


def ensure_key(name: str, key_id: str, secret: str) -> None:
    if call("GET", f"/v2/GetKeyInfo?id={key_id}", ok_404=True) is not None:
        say(f"ключ {name} уже есть")
        return
    call("POST", "/v2/ImportKey", {"name": name, "accessKeyId": key_id, "secretAccessKey": secret})
    say(f"ключ {name} создан")


def ensure_bucket(alias: str, max_bytes: int) -> str:
    info = call("GET", f"/v2/GetBucketInfo?globalAlias={alias}", ok_404=True)
    if info is None:
        info = call("POST", "/v2/CreateBucket", {"globalAlias": alias})
        say(f"бакет {alias} создан")
    else:
        say(f"бакет {alias} уже есть")
    bucket_id: str = info["id"]
    quotas = {"quotas": {"maxSize": max_bytes, "maxObjects": None}}
    call("POST", f"/v2/UpdateBucket?id={bucket_id}", quotas)
    return bucket_id


def allow(bucket_id: str, key_id: str, *, write: bool) -> None:
    call(
        "POST",
        "/v2/AllowBucketKey",
        {
            "bucketId": bucket_id,
            "accessKeyId": key_id,
            "permissions": {"read": True, "write": write, "owner": False},
        },
    )


def main() -> None:
    bucket = os.environ.get("S3_BUCKET", "videos")
    max_gb = float(os.environ.get("S3_BUCKET_MAX_GB", "50"))
    max_bytes = int(max_gb * 1_000_000_000)
    agent_id, agent_secret = env("S3_AGENT_KEY_ID"), env("S3_AGENT_SECRET")
    read_id, read_secret = env("S3_READ_KEY_ID"), env("S3_READ_SECRET")

    wait_for_api()
    ensure_layout(max_bytes)
    ensure_key("vd-agents", agent_id, agent_secret)
    ensure_key("vd-coordinator-read", read_id, read_secret)
    bucket_id = ensure_bucket(bucket, max_bytes)
    allow(bucket_id, agent_id, write=True)
    allow(bucket_id, read_id, write=False)
    say("готово")


if __name__ == "__main__":
    main()
