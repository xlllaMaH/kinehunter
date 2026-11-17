from collections.abc import AsyncIterator, Callable

import httpx
import pytest
from agent.target import (
    MAX_REDIRECTS,
    ResponseTooLargeError,
    TargetClient,
    TargetNotAllowedError,
    TargetUnavailableError,
    TooManyRedirectsError,
    make_http_client,
)

BASE = "http://mock:8001"
Handler = Callable[[httpx.Request], httpx.Response]


class Wire:
    def __init__(self, handler: Handler) -> None:
        self.handler = handler
        self.requests: list[httpx.Request] = []

    def client(self, **kwargs: object) -> TargetClient:
        def respond(request: httpx.Request) -> httpx.Response:
            self.requests.append(request)
            return self.handler(request)

        http = httpx.AsyncClient(transport=httpx.MockTransport(respond), follow_redirects=False)
        return TargetClient(http, **kwargs)  # type: ignore[arg-type]


class CountingLimiter:
    def __init__(self) -> None:
        self.acquired = 0

    async def acquire(self) -> None:
        self.acquired += 1


class ReportingLimiter(CountingLimiter):
    def __init__(self) -> None:
        super().__init__()
        self.reports: list[int | None] = []

    def report(self, status: int | None) -> None:
        self.reports.append(status)


@pytest.fixture(autouse=True)
def default_hosts(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ALLOWED_TARGET_HOSTS", raising=False)  # по умолчанию разрешён только mock


def ok(text: str = "hello") -> httpx.Response:
    return httpx.Response(200, text=text)


# --- хост ----------------------------------------------------------------------------------


async def test_every_answer_and_every_network_failure_is_reported_to_the_limiter() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/boom":
            raise httpx.ConnectError("down")
        return httpx.Response(429 if request.url.path == "/busy" else 200)

    limiter = ReportingLimiter()
    client = Wire(handler).client(limiter=limiter)
    await client.get(f"{BASE}/ok")
    await client.get(f"{BASE}/busy")
    with pytest.raises(TargetUnavailableError):
        await client.get(f"{BASE}/boom")
    assert limiter.reports == [200, 429, None]


async def test_a_limiter_without_feedback_still_works() -> None:
    limiter = CountingLimiter()
    await Wire(lambda r: ok()).client(limiter=limiter).get(f"{BASE}/x")
    assert limiter.acquired == 1


async def test_an_allowed_host_is_requested() -> None:
    wire = Wire(lambda r: ok("page"))
    response = await wire.client().get(f"{BASE}/16/master.m3u8")
    assert (response.status, response.text) == (200, "page")
    assert str(wire.requests[0].url) == f"{BASE}/16/master.m3u8"


@pytest.mark.parametrize(
    "url",
    [
        "https://kinescope.io/200810246",
        "http://evil.example/x",
        "ftp://mock/x",
        "http://mock.evil.example/x",
        "http://127.0.0.1:8001/x",
        "file:///etc/passwd",
    ],
)
async def test_a_forbidden_address_is_never_sent(url: str) -> None:
    wire = Wire(lambda r: ok())
    with pytest.raises(TargetNotAllowedError):
        await wire.client().get(url)
    assert wire.requests == []  # запрос даже не создан


async def test_a_host_becomes_allowed_only_through_the_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ALLOWED_TARGET_HOSTS", "mock,example.org")
    wire = Wire(lambda r: ok())
    assert (await wire.client().get("http://example.org/x")).status == 200


async def test_the_stream_checks_the_host_too() -> None:
    wire = Wire(lambda r: ok())
    with pytest.raises(TargetNotAllowedError):
        async with wire.client().stream("https://kinescope.io/x"):
            pass
    assert wire.requests == []


# --- редиректы -----------------------------------------------------------------------------


async def test_a_308_to_a_relative_address_is_followed() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/16":
            return httpx.Response(308, headers={"location": "/NnseWkM9"})
        return ok("the page")

    wire = Wire(handler)
    response = await wire.client().get(f"{BASE}/16")
    assert response.text == "the page"
    assert response.url == f"{BASE}/NnseWkM9"
    assert [r.url.path for r in wire.requests] == ["/16", "/NnseWkM9"]


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
async def test_every_redirect_status_is_followed(status: int) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/a":
            return httpx.Response(status, headers={"location": "/b"})
        return ok("b")

    assert (await Wire(handler).client().get(f"{BASE}/a")).text == "b"


async def test_a_redirect_to_a_foreign_host_is_not_followed() -> None:
    wire = Wire(lambda r: httpx.Response(308, headers={"location": "https://evil.example/steal"}))
    with pytest.raises(TargetNotAllowedError):
        await wire.client().get(f"{BASE}/16")
    assert len(wire.requests) == 1  # на чужой хост второй запрос не ушёл


async def test_a_redirect_to_the_real_site_is_blocked_while_it_is_not_allowed() -> None:
    wire = Wire(lambda r: httpx.Response(301, headers={"location": "https://kinescope.io/abc"}))
    with pytest.raises(TargetNotAllowedError):
        await wire.client().get(f"{BASE}/16")


async def test_redirect_loops_are_cut() -> None:
    wire = Wire(lambda r: httpx.Response(308, headers={"location": "/again"}))
    with pytest.raises(TooManyRedirectsError):
        await wire.client().get(f"{BASE}/start")
    assert len(wire.requests) == MAX_REDIRECTS + 1


async def test_a_redirect_without_a_location_is_returned_as_is() -> None:
    wire = Wire(lambda r: httpx.Response(308))
    assert (await wire.client().get(f"{BASE}/x")).status == 308


# --- лимитер -------------------------------------------------------------------------------


async def test_the_limiter_is_asked_before_every_request_including_redirects() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/16":
            return httpx.Response(308, headers={"location": "/slug"})
        return ok()

    limiter = CountingLimiter()
    await Wire(handler).client(limiter=limiter).get(f"{BASE}/16")
    assert limiter.acquired == 2


async def test_a_forbidden_address_does_not_spend_a_token() -> None:
    limiter = CountingLimiter()
    with pytest.raises(TargetNotAllowedError):
        await Wire(lambda r: ok()).client(limiter=limiter).get("https://kinescope.io/x")
    assert limiter.acquired == 0


# --- статусы и ошибки ----------------------------------------------------------------------


@pytest.mark.parametrize("status", [401, 403, 404, 429, 500, 503])
async def test_error_statuses_are_returned_not_raised(status: int) -> None:
    wire = Wire(lambda r: httpx.Response(status, text="no", headers={"retry-after": "7"}))
    response = await wire.client().get(f"{BASE}/x")
    assert response.status == status
    assert response.headers["retry-after"] == "7"


@pytest.mark.parametrize(
    "error",
    [httpx.ConnectError("refused"), httpx.ReadTimeout("slow"), httpx.RemoteProtocolError("cut")],
)
async def test_network_failures_become_one_clear_error(error: Exception) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise error

    with pytest.raises(TargetUnavailableError, match=type(error).__name__):
        await Wire(handler).client().get(f"{BASE}/x")


async def test_the_error_message_does_not_contain_the_url() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    with pytest.raises(TargetUnavailableError) as info:
        await Wire(handler).client().get(f"{BASE}/secret-path?token=abc")
    assert "secret-path" not in str(info.value) and "token" not in str(info.value)


# --- размер --------------------------------------------------------------------------------


async def test_a_body_over_the_limit_is_refused_by_its_length() -> None:
    wire = Wire(lambda r: httpx.Response(200, content=b"x" * 5000))
    with pytest.raises(ResponseTooLargeError):
        await wire.client().get(f"{BASE}/big", max_bytes=1000)


async def test_a_body_over_the_limit_is_refused_while_reading_when_the_length_is_unknown() -> None:
    async def chunks() -> AsyncIterator[bytes]:
        for _ in range(100):
            yield b"x" * 100

    wire = Wire(lambda r: httpx.Response(200, content=chunks()))
    with pytest.raises(ResponseTooLargeError):
        await wire.client().get(f"{BASE}/big", max_bytes=1000)


async def test_a_body_exactly_at_the_limit_is_accepted() -> None:
    wire = Wire(lambda r: httpx.Response(200, content=b"x" * 1000))
    assert len((await wire.client().get(f"{BASE}/ok", max_bytes=1000)).body) == 1000


async def test_stream_gives_large_bodies_piece_by_piece() -> None:
    wire = Wire(lambda r: httpx.Response(200, content=b"y" * 100_000))
    total = 0
    async with wire.client().stream(f"{BASE}/seg") as response:
        async for chunk in response.aiter_bytes(8192):
            total += len(chunk)
    assert total == 100_000


async def test_text_decoding_never_raises_on_broken_bytes() -> None:
    wire = Wire(lambda r: httpx.Response(200, content=b"abc\xff\xfedef"))
    assert (await wire.client().get(f"{BASE}/x")).text.startswith("abc")


# --- настоящий клиент ----------------------------------------------------------------------


async def test_the_real_client_does_not_follow_redirects_or_keep_cookies_by_itself() -> None:
    http = make_http_client()
    try:
        assert http.follow_redirects is False
        assert http.headers["user-agent"].startswith("video-discovery-lab/")
        assert len(http.cookies) == 0
    finally:
        await http.aclose()


async def test_the_user_agent_is_sent_and_says_what_this_is() -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers["user-agent"])
        return ok()

    http = make_http_client(transport=httpx.MockTransport(handler))
    await TargetClient(http).get(f"{BASE}/x")
    await http.aclose()
    assert seen and "student project" in seen[0]


# --- имя агента для мока (5.10) -------------------------------------------------------------


async def test_the_worker_id_header_goes_only_where_it_is_asked_for() -> None:
    seen: list[httpx.Headers] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers)
        return httpx.Response(200)

    for worker_id in ("worker-02", None):
        http = make_http_client(transport=httpx.MockTransport(handler), worker_id=worker_id)
        await TargetClient(http).get("http://mock:8001/1")
        await http.aclose()
    assert seen[0]["x-worker-id"] == "worker-02"
    assert "x-worker-id" not in seen[1]
    assert seen[0]["user-agent"].startswith("video-discovery-lab")
