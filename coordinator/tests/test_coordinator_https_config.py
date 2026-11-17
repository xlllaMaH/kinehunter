"""Конфигурация HTTPS стенда (6.23): nginx перед координатором, агенты по HTTPS."""

import re

import pytest
import yaml
from coordinator_stack import ROOT

COMPOSE = yaml.safe_load((ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
NGINX = (ROOT / "deploy" / "nginx.conf").read_text(encoding="utf-8")
SERVICES = COMPOSE["services"]


def test_the_coordinator_port_is_not_published_to_the_host() -> None:
    assert "ports" not in SERVICES["coordinator"]
    assert SERVICES["coordinator"]["expose"] == ["8000"]


def test_the_only_way_in_is_https_through_the_proxy() -> None:
    ports = SERVICES["proxy"]["ports"]
    assert len(ports) == 1 and ports[0].endswith(":8443")
    assert "ssl" in NGINX and "listen 8443 ssl" in NGINX
    assert "listen 80" not in NGINX


def test_the_proxy_image_is_pinned_by_digest() -> None:
    assert re.fullmatch(
        r"nginx:\d+\.\d+\.\d+-alpine@sha256:[0-9a-f]{64}", SERVICES["proxy"]["image"]
    )


def test_old_tls_versions_are_off_and_security_headers_are_set() -> None:
    assert re.search(r"ssl_protocols\s+TLSv1\.2 TLSv1\.3;", NGINX)
    for header in ("Strict-Transport-Security", "X-Content-Type-Options", "X-Frame-Options"):
        assert header in NGINX


def test_sse_is_not_buffered() -> None:
    block = NGINX[NGINX.index("location = /api/stream") :]
    assert "proxy_buffering off;" in block.split("location /")[0]


def test_the_private_key_is_mounted_only_into_the_proxy() -> None:
    holders = [
        name
        for name, service in SERVICES.items()
        if any("server.key" in str(v) for v in service.get("volumes", []))
    ]
    assert holders == ["proxy"]


@pytest.mark.parametrize("worker", ["worker-01", "worker-02", "worker-03"])
def test_agents_use_https_and_trust_the_mounted_certificate(worker: str) -> None:
    service = SERVICES[worker]
    env = service["environment"]
    assert env["COORDINATOR_URL"] == "https://proxy:8443"
    assert env["COORDINATOR_CA_FILE"] == "/certs/ca.crt"
    assert any(str(v).endswith(":/certs/ca.crt:ro") for v in service["volumes"])
    assert "proxy" in service["depends_on"]


def test_the_coordinator_trusts_forwarded_addresses_for_audit_and_login_limits() -> None:
    command = SERVICES["coordinator"]["command"]
    assert "--proxy-headers" in command
    assert "X-Forwarded-For" in NGINX


def test_certificates_never_reach_git() -> None:
    assert "deploy/certs/" in (ROOT / ".gitignore").read_text(encoding="utf-8")
