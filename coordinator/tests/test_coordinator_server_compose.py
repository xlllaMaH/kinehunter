"""Надстройка для сервера (12.02, 12.03): что она отключает, что открывает наружу."""

from typing import Any

import yaml
from coordinator_stack import ROOT

STAND_ONLY = {
    "mock-origin",
    "toxiproxy",
    "worker-01",
    "worker-02",
    "worker-03",
    "node-exporter-01",
    "node-exporter-02",
    "node-exporter-03",
    "host-01",
    "host-02",
    "host-03",
}


class _Loader(yaml.SafeLoader):
    """Понимает теги compose `!reset` и `!override`: значение берётся как есть."""


def _plain(loader: _Loader, node: yaml.Node) -> Any:
    if isinstance(node, yaml.SequenceNode):
        return loader.construct_sequence(node, deep=True)
    return loader.construct_scalar(node)


_Loader.add_constructor("!reset", _plain)
_Loader.add_constructor("!override", _plain)

SERVER = yaml.load((ROOT / "docker-compose.server.yml").read_text(encoding="utf-8"), _Loader)  # noqa: S506
BASE = yaml.safe_load((ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
NGINX = (ROOT / "deploy" / "nginx.conf").read_text(encoding="utf-8")
PROM = yaml.safe_load(
    (ROOT / "deploy" / "prometheus" / "prometheus.server.yml").read_text(encoding="utf-8")
)
SERVICES = SERVER["services"]


def test_the_stand_only_services_move_to_a_profile_that_the_server_never_enables() -> None:
    for name in STAND_ONLY:
        assert SERVICES[name]["profiles"] == ["stand"], name
    # ни один сервис базового файла, нужный только стенду, не забыт
    mocks = {n for n, s in BASE["services"].items() if n.startswith(("worker-", "host-", "node-"))}
    assert mocks <= STAND_ONLY


def test_database_and_cache_are_not_published() -> None:
    assert SERVICES["postgres"]["ports"] == []
    assert SERVICES["redis"]["ports"] == []


def test_the_only_public_port_is_https_through_the_proxy() -> None:
    assert SERVICES["proxy"]["ports"] == ["${HTTPS_PORT:-443}:8443"]
    for name in ("garage", "loki", "alloy", "coordinator", "web"):
        assert "ports" not in SERVICES.get(name, {}) and "ports" not in BASE["services"][name]
    # Prometheus и Grafana в базовом файле слушают только loopback; надстройка этого не меняет
    for name in ("prometheus", "grafana"):
        assert all(p.startswith("127.0.0.1:") for p in BASE["services"][name]["ports"])
        assert "ports" not in SERVICES[name]


def test_agents_get_the_public_address_and_uploads_are_always_on() -> None:
    env = SERVICES["coordinator"]["environment"]
    assert env["AGENT_COORDINATOR_URL"].startswith("${SERVER_URL:?")
    assert env["S3_AGENT_UPLOADS"] == "true"
    # значения по умолчанию для агентов доходят до координатора (пустое поле формы не значит мок)
    for name in (
        "AGENT_TARGET_BASE_URL",
        "AGENT_ALLOWED_TARGET_HOSTS",
        "AGENT_DOWNLOAD_MAX_HEIGHT",
        "AGENT_STORAGE_LIMIT_MB",
        "AGENT_MIN_FREE_SPACE_MB",
    ):
        assert env[name] == "${" + name + ":-}"


def test_grafana_serves_from_the_sub_path_that_nginx_proxies() -> None:
    env = SERVICES["grafana"]["environment"]
    assert env["GF_SERVER_ROOT_URL"].endswith("/grafana/")
    assert env["GF_SERVER_SERVE_FROM_SUB_PATH"] == "true"
    block = NGINX[NGINX.index("location /grafana/") :].split("location /api/")[0]
    assert "set $grafana grafana:3000;" in block  # резолв при запросе, не при старте nginx
    assert "proxy_pass http://$grafana;" in block  # путь передаётся как есть
    assert "Upgrade" in block and "$connection_upgrade" in block
    assert "map $http_upgrade $connection_upgrade" in NGINX
    # /grafana без слэша не должен падать во фронт: редирект на /grafana/
    redirect = NGINX[NGINX.index("location = /grafana {") :].split("}")[0]
    assert "return 301 /grafana/;" in redirect
    assert "absolute_redirect off;" in redirect  # иначе в Location попадёт внутренний порт 8443


def test_prometheus_on_the_server_scrapes_only_what_it_can_reach() -> None:
    jobs = {job["job_name"] for job in PROM["scrape_configs"]}
    assert jobs == {"prometheus", "coordinator"}
    mount = SERVICES["prometheus"]["volumes"][0]
    assert mount == "./deploy/prometheus/prometheus.server.yml:/etc/prometheus/prometheus.yml:ro"
