"""Вход пользователей (6.18): argon2, JWT в httpOnly cookie."""

import time

import httpx
import jwt
import pytest
from coordinator.config import Settings
from coordinator.db.session import create_engine
from coordinator_stack import JWT_SECRET, Api
from sqlalchemy import text

from coordinator import auth

pytestmark = pytest.mark.integration

PASSWORD = "correct horse battery"


async def make_user(
    api: Api, username: str, roles: tuple[str, ...] = ("viewer",), *, active: bool = True
) -> int:
    engine = create_engine(api.stack.database_url)
    try:
        async with engine.begin() as conn:
            for role in ("viewer", "operator", "admin"):
                await conn.execute(
                    text("INSERT INTO roles (name) VALUES (:r) ON CONFLICT DO NOTHING"),
                    {"r": role},
                )
            user_id = await conn.scalar(
                text(
                    "INSERT INTO users (username, password_hash, is_active) "
                    "VALUES (:u, :h, :a) RETURNING id"
                ),
                {"u": username, "h": auth.hash_password(PASSWORD), "a": active},
            )
            for role in roles:
                await conn.execute(
                    text(
                        "INSERT INTO user_roles (user_id, role_id) "
                        "SELECT :u, id FROM roles WHERE name = :r"
                    ),
                    {"u": user_id, "r": role},
                )
            return int(user_id)  # type: ignore[arg-type]
    finally:
        await engine.dispose()


async def login(api: Api, username: str, password: str = PASSWORD) -> httpx.Response:
    return await api.client.post(
        "/api/auth/login", json={"username": username, "password": password}
    )


async def test_login_sets_an_httponly_cookie_and_returns_the_user(api: Api) -> None:
    await make_user(api, "login-ok", ("viewer", "operator"))
    response = await login(api, "login-ok")
    assert response.status_code == 200, response.text
    body = response.json()
    assert (body["username"], body["roles"]) == ("login-ok", ["operator", "viewer"])
    cookie = response.headers["set-cookie"]
    assert cookie.startswith("access_token=")
    assert "httponly" in cookie.lower()
    assert "samesite=strict" in cookie.lower()
    assert PASSWORD not in response.text
    assert "password" not in response.text


async def test_the_login_is_case_insensitive_and_me_works_with_the_cookie(api: Api) -> None:
    await make_user(api, "login-case")
    assert (await login(api, "  Login-Case ")).status_code == 200
    me = await api.client.get("/api/auth/me")
    assert me.status_code == 200
    assert me.json()["username"] == "login-case"


async def test_the_secure_flag_follows_the_setting(api: Api) -> None:
    await make_user(api, "login-secure")
    api.app.state.settings.cookie_secure = True
    response = await login(api, "login-secure")
    assert "secure" in response.headers["set-cookie"].lower().replace("samesite", "")


async def test_wrong_password_unknown_user_and_disabled_user_look_the_same(api: Api) -> None:
    await make_user(api, "login-off", active=False)
    await make_user(api, "login-real")
    answers = [
        await login(api, "login-real", "wrong password"),
        await login(api, "nobody-at-all"),
        await login(api, "login-off"),
    ]
    assert {r.status_code for r in answers} == {401}
    assert len({r.text for r in answers}) == 1
    assert all("set-cookie" not in r.headers for r in answers)


async def test_repeated_failures_lock_the_login_out(api: Api) -> None:
    await make_user(api, "login-brute")
    limit = api.app.state.settings.login_max_failures
    for _ in range(limit):
        assert (await login(api, "login-brute", "nope nope nope")).status_code == 401
    locked = await login(api, "login-brute", PASSWORD)  # даже верный пароль не пускает
    assert locked.status_code == 429
    assert int(locked.headers["retry-after"]) > 0
    # чужой логин с того же адреса не затронут
    await make_user(api, "login-bystander")
    assert (await login(api, "login-bystander")).status_code == 200


async def test_a_good_login_resets_the_failure_counter(api: Api) -> None:
    await make_user(api, "login-reset")
    for _ in range(api.app.state.settings.login_max_failures - 1):
        await login(api, "login-reset", "nope nope nope")
    assert (await login(api, "login-reset")).status_code == 200
    assert (await login(api, "login-reset", "nope nope nope")).status_code == 401  # не 429


async def test_me_needs_a_valid_cookie(api: Api) -> None:
    user_id = await make_user(api, "login-me")
    assert (await api.client.get("/api/auth/me")).status_code == 401
    settings = api.app.state.settings
    forged = jwt.encode(
        {"sub": str(user_id), "iat": 1, "exp": int(time.time()) + 600}, "a" * 40, algorithm="HS256"
    )
    expired = auth.create_token(settings, user_id, now=time.time() - 7200)
    unsigned = jwt.encode(
        {"sub": str(user_id), "iat": 1, "exp": int(time.time()) + 600}, None, algorithm="none"
    )
    for token in (forged, expired, unsigned, "garbage"):
        api.client.cookies.set("access_token", token)
        assert (await api.client.get("/api/auth/me")).status_code == 401, token[:20]


async def test_a_user_disabled_after_login_is_locked_out_at_once(api: Api) -> None:
    user_id = await make_user(api, "login-fired")
    await login(api, "login-fired")
    assert (await api.client.get("/api/auth/me")).status_code == 200
    engine = create_engine(api.stack.database_url)
    try:
        async with engine.begin() as conn:
            await conn.execute(
                text("UPDATE users SET is_active = false WHERE id = :i"), {"i": user_id}
            )
    finally:
        await engine.dispose()
    assert (await api.client.get("/api/auth/me")).status_code == 401


async def test_logout_clears_the_cookie(api: Api) -> None:
    await make_user(api, "login-out")
    await login(api, "login-out")
    response = await api.client.post(
        "/api/auth/logout", headers={"X-CSRF-Token": api.client.cookies["csrf_token"]}
    )
    assert response.status_code == 204
    assert "access_token=" in response.headers["set-cookie"]
    assert (await api.client.get("/api/auth/me")).status_code == 401


async def test_without_a_secret_the_login_is_disabled(api: Api) -> None:
    api.app.state.settings.jwt_secret = None
    assert (await login(api, "whoever")).status_code == 503
    assert (await api.client.get("/api/auth/me")).status_code == 503


def test_the_secret_must_be_long_and_not_the_placeholder() -> None:
    base = {"database_url": "postgresql+asyncpg://u:p@h/d", "_env_file": None}
    with pytest.raises(ValueError, match="32"):
        Settings(**base, jwt_secret="short")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="placeholder"):
        Settings(**base, jwt_secret="change-me-" + "x" * 40)  # type: ignore[arg-type]
    assert Settings(**base, jwt_secret=JWT_SECRET).jwt_secret is not None  # type: ignore[arg-type]


def test_a_password_hash_is_argon2id_and_verifies() -> None:
    hashed = auth.hash_password(PASSWORD)
    assert hashed.startswith("$argon2id$")
    assert PASSWORD not in hashed
    assert auth._verify(hashed, PASSWORD) is True
    assert auth._verify(hashed, PASSWORD + "x") is False
    assert auth._verify(None, PASSWORD) is False
