"""Раздача фронта (7.11): контейнер web за TLS-прокси, один вход на https://localhost:8443."""

import re

import yaml
from coordinator_stack import ROOT

COMPOSE = yaml.safe_load((ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
SERVICES = COMPOSE["services"]
PROXY_CONF = (ROOT / "deploy" / "nginx.conf").read_text(encoding="utf-8")
WEB_CONF = (ROOT / "frontend" / "nginx.conf").read_text(encoding="utf-8")
DOCKERFILE = (ROOT / "frontend" / "Dockerfile").read_text(encoding="utf-8")


def _location(conf: str, header: str) -> str:
    """Тело блока location: от заголовка до закрывающей скобки."""
    start = conf.index(header)
    return conf[start : conf.index("}", start)]


def test_the_web_container_is_not_published_to_the_host() -> None:
    web = SERVICES["web"]
    assert "ports" not in web
    assert web["expose"] == ["8080"]
    assert web["build"]["context"] == "./frontend"


def test_the_proxy_waits_for_the_web_container() -> None:
    assert SERVICES["proxy"]["depends_on"]["web"]["condition"] == "service_healthy"
    assert SERVICES["proxy"]["depends_on"]["coordinator"]["condition"] == "service_healthy"


def test_api_paths_go_to_the_coordinator() -> None:
    for header in (
        "location = /api/stream",
        "location /api/",
        "location = /openapi.json",
        "location = /health",
    ):
        assert "proxy_pass http://coordinator:8000;" in _location(PROXY_CONF, header), header


def test_everything_else_goes_to_the_frontend() -> None:
    assert "proxy_pass http://web:8080;" in _location(PROXY_CONF, "location / {")


def test_the_proxy_still_has_only_the_tls_listener() -> None:
    assert "listen 8443 ssl" in PROXY_CONF and "listen 80" not in PROXY_CONF


def test_the_frontend_is_a_single_page_app_with_a_strict_policy() -> None:
    assert "try_files $uri /index.html;" in _location(WEB_CONF, "location / {")
    # несуществующий файл в /assets/ это 404, а не страница приложения
    assert "try_files $uri =404;" in _location(WEB_CONF, "location /assets/")
    policy = re.search(r'Content-Security-Policy "([^"]+)"', WEB_CONF)
    assert policy is not None
    text = policy.group(1)
    assert "script-src 'self'" in text
    assert "connect-src 'self'" in text
    assert "frame-ancestors 'none'" in text
    assert "unsafe-eval" not in text
    assert "script-src 'self' 'unsafe-inline'" not in text


def test_the_frontend_images_are_pinned_by_digest() -> None:
    images = re.findall(r"^FROM (\S+)", DOCKERFILE, flags=re.MULTILINE)
    assert len(images) == 2
    for image in images:
        assert re.search(r"@sha256:[0-9a-f]{64}$", image), image
    # тот же nginx, что у proxy
    assert images[1] == SERVICES["proxy"]["image"]


def test_dependencies_are_installed_from_the_lockfile_without_install_scripts() -> None:
    assert "npm ci --ignore-scripts" in DOCKERFILE
    npmrc = (ROOT / "frontend" / ".npmrc").read_text(encoding="utf-8")
    assert "ignore-scripts=true" in npmrc and "save-exact=true" in npmrc
    assert (ROOT / "frontend" / "package-lock.json").is_file()


def test_node_modules_and_build_output_stay_out_of_git_and_images() -> None:
    gitignore = (ROOT / ".gitignore").read_text(encoding="utf-8")
    assert "node_modules/" in gitignore and "dist/" in gitignore
    ignore = (ROOT / "frontend" / ".dockerignore").read_text(encoding="utf-8")
    assert "node_modules" in ignore and "dist" in ignore
