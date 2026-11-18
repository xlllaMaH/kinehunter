"""Артефакт агента для деплоя (9.13): wheel `vd-agent`, wheel `vd-shared` и requirements с хешами.

Всё это собирает Dockerfile координатора из исходников репозитория и uv.lock: на сервер уходит
ровно тот код и те версии зависимостей, что проверены в тестах, а не то, что окажется в PyPI в
момент деплоя. Установка на сервере идёт с `--require-hashes`, подмена пакета по дороге не пройдёт.
"""

import hashlib
import re
from dataclasses import dataclass
from pathlib import Path

DEFAULT_DIR = Path("/app/agent-dist")
_WHEEL = re.compile(r"^(?P<name>[A-Za-z0-9_]+)-(?P<version>[0-9][^-]*)-.+\.whl$")


class ArtifactError(Exception):
    """Артефакта нет или он неполный (координатор запущен не из образа, собранного Dockerfile)."""


@dataclass(frozen=True)
class AgentArtifact:
    version: str  # версия vd-agent: её же агент сообщает при регистрации
    wheels: dict[str, bytes]  # имя файла -> содержимое (агент и общий пакет)
    requirements: bytes
    digest: str  # короткий хеш содержимого: видно, что обновление не то же самое, что стоит

    @property
    def agent_wheel(self) -> str:
        return next(name for name in self.wheels if name.startswith("vd_agent-"))


def load_artifact(directory: Path = DEFAULT_DIR) -> AgentArtifact:
    if not directory.is_dir():
        raise ArtifactError(f"agent artifact directory {directory} does not exist")
    wheels = {path.name: path.read_bytes() for path in sorted(directory.glob("*.whl"))}
    agent = [name for name in wheels if name.startswith("vd_agent-")]
    shared = [name for name in wheels if name.startswith("vd_shared-")]
    if len(agent) != 1 or len(shared) != 1:
        raise ArtifactError("agent artifact must hold exactly one vd_agent and one vd_shared wheel")
    requirements_path = directory / "requirements.txt"
    if not requirements_path.is_file():
        raise ArtifactError("agent artifact has no requirements.txt")
    requirements = requirements_path.read_bytes()
    if b"--hash=sha256:" not in requirements:
        raise ArtifactError("requirements.txt has no hashes: refusing to deploy unpinned packages")
    match = _WHEEL.match(agent[0])
    if match is None:
        raise ArtifactError(f"cannot read the version from {agent[0]}")
    digest = hashlib.sha256()
    for name in sorted(wheels):
        digest.update(wheels[name])
    digest.update(requirements)
    return AgentArtifact(
        version=match.group("version"),
        wheels=wheels,
        requirements=requirements,
        digest=digest.hexdigest()[:12],
    )
