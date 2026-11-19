"""Тестовый SSH-сервер: без рабочего входа по SSH тесты клиента пропускаются, а не падают."""

import fake_sshd
import pytest
from fake_sshd import FakeSshd


async def test_a_machine_where_local_ssh_login_hangs_skips_the_ssh_tests(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(fake_sshd, "_LOOPBACK_SSH_WORKS", False)
    with pytest.raises(pytest.skip.Exception):
        await FakeSshd(password="x").start()


async def test_the_probe_passes_here_and_the_real_server_starts() -> None:
    server = await FakeSshd(password="x").start()
    try:
        assert server.port > 0
        assert fake_sshd._LOOPBACK_SSH_WORKS is True
    finally:
        await server.stop()
