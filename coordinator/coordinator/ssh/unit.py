"""systemd-юнит агента и файл его настроек (9.04).

Агент работает от отдельного пользователя `vd-agent` без оболочки и без прав root; настройки и
ключ регистрации лежат в `/etc/vd-agent/agent.env` с правами 0600 (читает только systemd при
старте). При падении юнит поднимается заново (`Restart=on-failure`), при остановке агент успевает
дослать результаты (SIGTERM и запас по времени).
"""

import re
from dataclasses import dataclass, field

USER = "vd-agent"
SERVICE = "vd-agent.service"
OPT_DIR = "/opt/vd-agent"
VENV_DIR = f"{OPT_DIR}/venv"
CONFIG_DIR = "/etc/vd-agent"
ENV_FILE = f"{CONFIG_DIR}/agent.env"
CA_FILE = f"{CONFIG_DIR}/ca.crt"
DATA_DIR = "/var/lib/vd-agent/data"
UNIT_PATH = f"/etc/systemd/system/{SERVICE}"

# Какие настройки агента можно задать из интерфейса (остальное фиксируем сами) и их проверка.
# Значение попадает в файл `KEY=value` построчно, поэтому только безопасные символы (без пробелов,
# кавычек и переводов строк): иначе лишняя строка внутри значения стала бы чужой настройкой.
_SAFE_VALUE = re.compile(r"^[A-Za-z0-9._:/,*@+=-]{1,300}$")
_INT_KEYS = {
    "DOWNLOAD_MAX_HEIGHT": (144, 4320),
    "STORAGE_LIMIT_MB": (0, 100_000_000),
    "MIN_FREE_SPACE_MB": (0, 100_000_000),
    "DOWNLOAD_WORKERS": (1, 64),
    "METRICS_PORT": (0, 65535),
}
_STR_KEYS = {"TARGET_BASE_URL", "ALLOWED_TARGET_HOSTS"}
ALLOWED_SETTINGS = frozenset(_INT_KEYS) | _STR_KEYS


class SettingsError(ValueError):
    """Недопустимая настройка агента."""


def validate_agent_settings(raw: dict[str, object]) -> dict[str, str]:
    """Оставляет только разрешённые ключи и проверяет значения; иначе SettingsError."""
    clean: dict[str, str] = {}
    for key, value in raw.items():
        if key not in ALLOWED_SETTINGS:
            raise SettingsError(f"unknown agent setting {key}")
        text = str(value).strip()
        if key in _INT_KEYS:
            low, high = _INT_KEYS[key]
            if not text.lstrip("-").isdigit() or not low <= int(text) <= high:
                raise SettingsError(f"{key} must be an integer from {low} to {high}")
        elif key == "TARGET_BASE_URL" and not text.startswith(("http://", "https://")):
            raise SettingsError("TARGET_BASE_URL must start with http:// or https://")
        if not _SAFE_VALUE.match(text):
            raise SettingsError(f"{key} has characters that are not allowed")
        clean[key] = text
    return clean


@dataclass(frozen=True)
class AgentEnv:
    name: str
    threads: int
    coordinator_url: str
    enrollment_key: str = field(repr=False)
    settings: dict[str, str] = field(default_factory=dict)


_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")


def render_env(env: AgentEnv) -> str:
    """Содержимое /etc/vd-agent/agent.env."""
    if not _NAME.match(env.name):
        raise SettingsError("the agent name may contain letters, digits, dot, dash and underscore")
    if not _SAFE_VALUE.match(env.coordinator_url):
        raise SettingsError("the coordinator URL has characters that are not allowed")
    if not re.match(r"^[A-Za-z0-9._~+/=-]{8,200}$", env.enrollment_key):
        raise SettingsError("the enrollment key has characters that are not allowed")
    values = {
        "WORKER_NAME": env.name,
        "COORDINATOR_URL": env.coordinator_url,
        "COORDINATOR_CA_FILE": CA_FILE,
        "THREADS": str(env.threads),
        "STORAGE_PATH": DATA_DIR,
        "AGENT_ENROLLMENT_KEY": env.enrollment_key,
        **validate_agent_settings(dict(env.settings)),
    }
    return "".join(f"{key}={value}\n" for key, value in values.items())


def render_unit(*, sandbox: bool) -> str:
    """Юнит агента. `sandbox=False` для контейнеров: systemd там не умеет изолировать файлы."""
    lines = [
        "[Unit]",
        "Description=Video discovery agent",
        "After=network-online.target",
        "Wants=network-online.target",
        "",
        "[Service]",
        "Type=simple",
        f"User={USER}",
        f"Group={USER}",
        f"EnvironmentFile={ENV_FILE}",
        f"ExecStart={VENV_DIR}/bin/python -m agent",
        f"WorkingDirectory={DATA_DIR}",
        "Restart=on-failure",
        "RestartSec=5",
        "KillSignal=SIGTERM",
        "TimeoutStopSec=40",
        "NoNewPrivileges=true",
    ]
    if sandbox:
        lines += [
            "ProtectSystem=strict",
            "ProtectHome=true",
            "PrivateTmp=true",
            "ProtectKernelTunables=true",
            "ProtectControlGroups=true",
            f"ReadWritePaths={DATA_DIR}",
        ]
    lines += ["", "[Install]", "WantedBy=multi-user.target", ""]
    return "\n".join(lines)
