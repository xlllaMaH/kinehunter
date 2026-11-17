"""CSRF: двойная отправка токена на изменяющих запросах (6.19)."""

import pytest
from coordinator_stack import PASSWORD, Api, anonymous, make_user
from test_coordinator_auth_login import login

from coordinator import auth

pytestmark = pytest.mark.integration


@pytest.fixture(autouse=True)
def _signed_out(api: Api) -> None:
    anonymous(api)


async def logged_in(api: Api, name: str) -> str:
    await make_user(api, name)
    response = await login(api, name)
    assert response.status_code == 200
    return str(response.json()["csrf_token"])


async def test_login_hands_out_a_readable_csrf_cookie_and_the_same_token_in_the_body(
    api: Api,
) -> None:
    csrf = await logged_in(api, "csrf-a")
    assert api.client.cookies["csrf_token"] == csrf
    headers = api.client.cookies.jar
    cookies = {c.name: c for c in headers}
    assert cookies["access_token"].has_nonstandard_attr("HttpOnly")
    assert not cookies["csrf_token"].has_nonstandard_attr("HttpOnly")  # страница должна её читать
    me = await api.client.get("/api/auth/me")
    assert me.json()["csrf_token"] == csrf


async def test_a_changing_request_without_the_header_is_refused(api: Api) -> None:
    await logged_in(api, "csrf-b")
    response = await api.client.post("/api/auth/logout")
    assert response.status_code == 403
    assert response.json()["code"] == "csrf_failed"
    assert (await api.client.get("/api/auth/me")).status_code == 200  # вход не потерян


async def test_a_wrong_header_is_refused_and_the_right_one_works(api: Api) -> None:
    csrf = await logged_in(api, "csrf-c")
    wrong = await api.client.post("/api/auth/logout", headers={"X-CSRF-Token": "x" * len(csrf)})
    assert wrong.status_code == 403
    ok = await api.client.post("/api/auth/logout", headers={"X-CSRF-Token": csrf})
    assert ok.status_code == 204


async def test_the_header_must_match_the_cookie_too(api: Api) -> None:
    csrf = await logged_in(api, "csrf-d")
    api.client.cookies.set("csrf_token", "attacker-planted-value")  # подмена cookie соседним сайтом
    response = await api.client.post("/api/auth/logout", headers={"X-CSRF-Token": csrf})
    assert response.status_code == 403
    response = await api.client.post(
        "/api/auth/logout", headers={"X-CSRF-Token": "attacker-planted-value"}
    )
    assert response.status_code == 403  # не совпадает со значением внутри подписанного токена


async def test_a_token_from_another_session_does_not_work(api: Api) -> None:
    await logged_in(api, "csrf-e")
    other = auth.new_csrf_token()
    api.client.cookies.set("csrf_token", other)
    response = await api.client.post("/api/auth/logout", headers={"X-CSRF-Token": other})
    assert response.status_code == 403


async def test_safe_methods_need_no_csrf_token(api: Api) -> None:
    await logged_in(api, "csrf-f")
    api.client.cookies.delete("csrf_token")
    assert (await api.client.get("/api/auth/me")).status_code == 200


async def test_agent_endpoints_do_not_use_csrf(api: Api) -> None:
    # агент ходит с токеном в заголовке, браузерных cookie у него нет
    response = await api.client.post(
        "/api/workers/register",
        json={"idempotency_key": "k", "name": "csrf-agent", "threads": 2},
        headers={"X-Enrollment-Key": "test-enrollment-key"},
    )
    assert response.status_code == 200, PASSWORD
