from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient
from mock.config import Settings, get_settings
from mock.domain.catalog import Outcome, resolve
from mock.main import app
from mock.middleware.chaos import CHAOS, SCENARIOS, ChaosConfig, Scenario
from mock.middleware.stats import STATS

SETTINGS = Settings(seed=42, found_ratio=0.3, min_size=5_000, max_size=40_000, segment_bytes=8_000)


@pytest.fixture
def client() -> Iterator[TestClient]:
    app.dependency_overrides[get_settings] = lambda: SETTINGS
    STATS.reset()
    CHAOS.reset()
    yield TestClient(app)
    CHAOS.reset()
    STATS.reset()
    app.dependency_overrides.clear()


def choose(client: TestClient, name: str) -> dict[str, object]:
    response = client.put("/_admin/scenario", json={"scenario": name})
    assert response.status_code == 200, response.text
    return response.json()


def test_by_default_the_scenario_is_normal_with_everything_off(client: TestClient) -> None:
    state = client.get("/_admin/scenario").json()
    assert state["scenario"] == "normal"
    assert state["config"] == ChaosConfig().model_dump(mode="json")


@pytest.mark.parametrize("name", ["normal", "rate_limit_storm", "flaky_5xx", "slow_network"])
def test_every_named_scenario_can_be_chosen_and_is_reported(client: TestClient, name: str) -> None:
    state = choose(client, name)
    assert state["scenario"] == name
    assert state["config"] == SCENARIOS[Scenario(name)].model_dump(mode="json")
    assert client.get("/_admin/scenario").json() == state


def test_rate_limit_storm_gives_a_lot_of_429_with_retry_after(client: TestClient) -> None:
    choose(client, "rate_limit_storm")
    responses = [client.get("/99999999") for _ in range(100)]
    limited = [r for r in responses if r.status_code == 429]
    assert 40 <= len(limited) <= 80
    assert all(r.headers["Retry-After"] == "2" for r in limited)
    assert {r.status_code for r in responses} == {404, 429}


def test_flaky_5xx_breaks_about_a_third_of_requests(client: TestClient) -> None:
    choose(client, "flaky_5xx")
    statuses = [client.get("/99999999").status_code for _ in range(200)]
    failed = sum(s >= 500 for s in statuses)
    assert 40 <= failed <= 85
    assert set(statuses) <= {404, 500, 502, 503}


def test_slow_network_keeps_answers_correct_but_slows_them(client: TestClient) -> None:
    video_id = next(i for i in range(100_000) if resolve(i, SETTINGS).outcome is Outcome.FOUND)
    choose(client, "slow_network")
    config = CHAOS.config
    assert config.delay_probability > 0
    assert config.slow_body_probability > 0
    assert 0 < config.truncate_probability <= 0.1  # обрывы редкие
    assert config.rate_limit_probability == 0
    assert config.server_error_probability == 0
    # страница id отвечает 308 как обычно, только с задержкой, если выпадет
    assert client.get(f"/{video_id}", follow_redirects=False).status_code == 308


def test_choosing_normal_switches_the_chaos_off_again(client: TestClient) -> None:
    choose(client, "rate_limit_storm")
    choose(client, "normal")
    assert all(client.get("/99999999").status_code == 404 for _ in range(50))


def test_a_scenario_replaces_the_previous_settings_entirely(client: TestClient) -> None:
    choose(client, "rate_limit_storm")
    choose(client, "flaky_5xx")
    assert CHAOS.config.rate_limit_probability == 0
    assert CHAOS.config.server_error_probability == 0.3


def test_manual_settings_show_up_as_custom(client: TestClient) -> None:
    CHAOS.configure(ChaosConfig(rate_limit_probability=0.1))
    assert client.get("/_admin/scenario").json()["scenario"] == "custom"


def test_reset_returns_to_normal(client: TestClient) -> None:
    choose(client, "flaky_5xx")
    assert client.post("/_admin/reset").status_code == 200
    assert client.get("/_admin/scenario").json()["scenario"] == "normal"


@pytest.mark.parametrize(
    "body", [{"scenario": "custom"}, {"scenario": "nope"}, {}, {"name": "normal"}]
)
def test_an_unknown_or_missing_scenario_is_refused_and_changes_nothing(
    client: TestClient, body: dict[str, str]
) -> None:
    choose(client, "flaky_5xx")
    assert client.put("/_admin/scenario", json=body).status_code == 422
    assert client.get("/_admin/scenario").json()["scenario"] == "flaky_5xx"


def test_the_scenario_ways_are_not_broken_by_the_chaos_themselves(client: TestClient) -> None:
    choose(client, "rate_limit_storm")
    assert all(client.get("/_admin/scenario").status_code == 200 for _ in range(20))
    assert all(client.get("/_health").status_code == 200 for _ in range(20))
