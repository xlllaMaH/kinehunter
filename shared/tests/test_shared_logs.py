"""Структурные логи и маскирование секретов (6.22)."""

import io
import json
import logging
from collections.abc import Iterator

import pytest
import structlog

from shared import logs

JWT = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.c2lnbmF0dXJlLXZhbHVl"
AGENT_TOKEN = "7." + "A1b2C3d4" * 6


@pytest.fixture(autouse=True)
def _clean() -> Iterator[None]:
    logs.clear_secrets()
    yield
    logs.clear_secrets()
    root = logging.getLogger()
    for handler in list(root.handlers):
        root.removeHandler(handler)
    structlog.reset_defaults()


@pytest.mark.parametrize(
    "text",
    [
        f"Authorization: Bearer {AGENT_TOKEN}",
        f"jwt {JWT} done",
        f"token {AGENT_TOKEN} issued",
        "postgresql+asyncpg://videodisc:hunter2pass@postgres:5432/db",
        "password=hunter2pass&user=a",
        '{"password": "hunter2pass", "user": "a"}',
        "jwt_secret = hunter2pass",
        "X-Enrollment-Key: enroll-hunter2pass",
    ],
)
def test_secrets_in_text_are_masked(text: str) -> None:
    masked = logs.mask_text(text)
    for secret in ("hunter2pass", AGENT_TOKEN, JWT, "enroll-hunter2pass"):
        assert secret not in masked, masked
    assert logs.MASK in masked


def test_ordinary_text_is_untouched() -> None:
    line = "chunk 5 done: ids 100-199, 12 found, user=admin host=mock:8001 version 1.2.3"
    assert logs.mask_text(line) == line


def test_known_secret_values_are_masked_anywhere() -> None:
    logs.register_secret("my-very-own-key-123")
    assert logs.mask_text("value is my-very-own-key-123!") == f"value is {logs.MASK}!"
    logs.register_secret("short")  # слишком короткие не регистрируются: замаскируют пол-лога
    assert logs.mask_text("a short story") == "a short story"


def test_dangerous_field_names_are_masked_in_nested_data() -> None:
    data = {
        "user": "bob",
        "password": "x",
        "headers": {"Authorization": "Bearer abcdef123456", "Cookie": "access_token=abc"},
        "items": [{"api_key": "k"}, "plain", {"note": f"token {AGENT_TOKEN}"}],
        "count": 3,
    }
    out = logs.mask_value(data)
    assert out["password"] == logs.MASK
    assert out["headers"] == {"Authorization": logs.MASK, "Cookie": logs.MASK}
    assert out["items"][0] == {"api_key": logs.MASK}
    assert AGENT_TOKEN not in json.dumps(out)
    assert (out["user"], out["count"]) == ("bob", 3)


def test_the_stdlib_filter_masks_message_and_arguments() -> None:
    record = logging.LogRecord(
        "x", logging.INFO, __file__, 1, "login %s with %s", ("bob", f"Bearer {AGENT_TOKEN}"), None
    )
    assert logs.MaskingFilter().filter(record) is True
    assert AGENT_TOKEN not in record.getMessage()
    assert record.args == ()


def run_with_output() -> io.StringIO:
    stream = io.StringIO()
    logs.configure_logging(service="test", level="DEBUG")
    handler = logging.getLogger().handlers[0]
    assert isinstance(handler, logging.StreamHandler)
    handler.setStream(stream)
    return stream


def test_structlog_lines_are_json_with_the_task_fields() -> None:
    stream = run_with_output()
    log = logs.get_logger("coordinator.test")
    log.info(
        "chunk_done",
        operation="chunk.complete",
        result="success",
        job_id=3,
        worker_id=2,
        chunk_id=11,
        external_id=1500,
        error_code=None,
    )
    line = json.loads(stream.getvalue().strip().splitlines()[-1])
    assert line["event"] == "chunk_done"
    assert line["level"] == "info"
    assert line["logger"] == "coordinator.test"
    assert line["service"] == "test"
    assert line["time"].endswith("Z")
    for key, value in (
        ("operation", "chunk.complete"),
        ("result", "success"),
        ("job_id", 3),
        ("worker_id", 2),
        ("chunk_id", 11),
        ("external_id", 1500),
    ):
        assert line[key] == value


def test_structlog_masks_secrets_before_output() -> None:
    logs.register_secret("known-enroll-key")
    stream = run_with_output()
    log = logs.get_logger("t")
    log.warning(
        "bad request",
        password="hunter2pass",
        authorization=f"Bearer {AGENT_TOKEN}",
        note="key known-enroll-key was used",
        nested={"token": AGENT_TOKEN, "ok": 1},
    )
    out = stream.getvalue()
    for secret in ("hunter2pass", AGENT_TOKEN, "known-enroll-key"):
        assert secret not in out
    assert json.loads(out.strip().splitlines()[-1])["nested"] == {"token": logs.MASK, "ok": 1}


def test_stdlib_loggers_also_come_out_as_masked_json() -> None:
    stream = run_with_output()
    logging.getLogger("uvicorn.error").warning("conn %s", "postgresql://u:hunter2pass@h/d")
    logging.getLogger("coordinator.x").error("token %s leaked", AGENT_TOKEN)
    lines = [json.loads(x) for x in stream.getvalue().strip().splitlines()]
    assert len(lines) == 2
    assert "hunter2pass" not in stream.getvalue()
    assert AGENT_TOKEN not in stream.getvalue()
    assert lines[1]["level"] == "error"


def test_exception_text_is_masked_too() -> None:
    stream = run_with_output()
    try:
        raise RuntimeError("cannot connect: postgresql://u:hunter2pass@h/d")
    except RuntimeError:
        logging.getLogger("t").exception("boom")
    out = stream.getvalue()
    assert "hunter2pass" not in out
    assert "RuntimeError" in out  # трассировка не потеряна


def test_reconfiguring_does_not_duplicate_lines() -> None:
    stream = run_with_output()
    logs.configure_logging(service="test", level="DEBUG")
    handler = logging.getLogger().handlers[0]
    assert isinstance(handler, logging.StreamHandler)
    handler.setStream(stream)
    logging.getLogger("t").info("once")
    assert len(stream.getvalue().strip().splitlines()) == 1


@pytest.mark.parametrize(
    "text",
    [
        "login body {'username': 'bob', 'password': 'correct horse battery'}",
        '{"password": "correct horse battery"}',
        "token='two words secret'",
    ],
)
def test_quoted_values_with_spaces_are_masked_whole(text: str) -> None:
    masked = logs.mask_text(text)
    for part in ("correct", "horse", "battery", "two words", "secret'"):
        assert part not in masked.replace("password", "").replace("token", ""), masked
    assert logs.MASK in masked
