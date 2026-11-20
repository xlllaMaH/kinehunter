"""Список агентов для Prometheus (этап 13): адреса берутся из развёрнутых серверов."""

import pytest
from coordinator_stack import Api
from sqlalchemy import text

pytestmark = pytest.mark.integration

URL = "/internal/prometheus/agents"


async def add_server(
    api: Api, name: str, host: str, status: str, settings: str = "{}", port: int = 22
) -> None:
    async with api.app.state.session_factory() as session, session.begin():
        await session.execute(
            text(
                "INSERT INTO servers (name, host, port, ssh_user, auth_type, secret_enc, status, "
                "agent_settings) VALUES (:n, :h, :p, 'deploy', 'password', 'x', :s, "
                "CAST(:a AS jsonb))"
            ),
            {"n": name, "h": host, "p": port, "s": status, "a": settings},
        )


async def targets(api: Api) -> dict[str, list[str]]:
    response = await api.client.get(URL)
    assert response.status_code == 200, response.text
    return {item["labels"]["worker"]: item["targets"] for item in response.json()}


async def test_only_deployed_servers_become_targets_with_the_worker_label(api: Api) -> None:
    await add_server(api, "sd-ok", "198.51.100.10", "deployed")
    await add_server(api, "sd-new", "198.51.100.11", "new")
    await add_server(api, "sd-failed", "198.51.100.12", "failed")
    await add_server(api, "sd-checked", "198.51.100.13", "checked")
    found = await targets(api)
    assert found["sd-ok"] == ["198.51.100.10:9101"]
    assert not {"sd-new", "sd-failed", "sd-checked"} & set(found)


async def test_the_metrics_port_comes_from_the_agent_settings_and_zero_turns_it_off(
    api: Api,
) -> None:
    await add_server(api, "sd-port", "198.51.100.20", "deployed", '{"METRICS_PORT": 9555}')
    await add_server(api, "sd-off", "198.51.100.21", "deployed", '{"METRICS_PORT": 0}')
    await add_server(api, "sd-junk", "198.51.100.22", "deployed", '{"METRICS_PORT": "abc"}')
    found = await targets(api)
    assert found["sd-port"] == ["198.51.100.20:9555"]
    assert "sd-off" not in found  # метрики выключены
    assert found["sd-junk"] == ["198.51.100.22:9101"]  # мусор вместо порта: порт по умолчанию


async def test_an_ipv6_host_is_put_in_brackets(api: Api) -> None:
    await add_server(api, "sd-v6", "2001:db8::5", "deployed")
    assert (await targets(api))["sd-v6"] == ["[2001:db8::5]:9101"]


async def test_the_answer_has_no_secrets_and_is_not_in_the_public_api_schema(api: Api) -> None:
    await add_server(api, "sd-secret", "198.51.100.30", "deployed")
    body = (await api.client.get(URL)).text
    assert "secret_enc" not in body and "deploy" not in body.replace("deployed", "")
    schema = (await api.client.get("/openapi.json")).json()
    assert URL not in schema["paths"]
