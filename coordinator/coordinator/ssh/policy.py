"""Denylist опасных команд для терминала (9.08).

Это страховка от случайной беды (опечатка `rm -rf /`, остановка сети, перезагрузка боевого
сервера), а не граница безопасности: ввод идёт в настоящую оболочку, где его можно изменить
стрелками, дополнением по Tab, историей, переменными или другим интерпретатором, и координатор
этого не видит. Главная защита это права (терминал только у admin), журнал и автозакрытие.

Строка разбирается как оболочка: делится по `;`, `&&`, `||`, `&`, переводам строк, снимаются
обёртки (`sudo`, `env`, `nohup`, `time`...) и путь к программе (`/bin/rm` это `rm`), кавычки
снимаются (`"r"m` это `rm`). Решение принимается по имени команды и её аргументам.
"""

import re
import shlex
from dataclasses import dataclass

_SPLIT = re.compile(r"\s*(?:;|&&|\|\||\||&|\n)\s*")
_PIPE_TO_SHELL = re.compile(r"\|\s*(?:sudo\s+(?:-\S+\s+)*)?(?:\S*/)?(?:ba|z|da|k|c|tc)?sh\b")
_FORK_BOMB = re.compile(r":\s*\(\s*\)\s*\{.*:\s*\|\s*:.*\}")
_REDIRECT_TO_DISK = re.compile(r">\s*/dev/(?:sd|nvme|vd|hd|xvd|mmcblk)\w*")

_WRAPPERS = {
    "sudo",
    "env",
    "command",
    "exec",
    "nohup",
    "time",
    "nice",
    "ionice",
    "stdbuf",
    "setsid",
}
# опции обёрток, у которых есть отдельное значение: `sudo -u root`, `nice -n 5`
_WRAPPER_VALUE_OPTIONS = {"-u", "-g", "-n", "-c", "-p", "-h", "-r", "-t", "-C", "-D", "-U"}

_DANGEROUS_ROOTS = {
    "/", "/*", "~", "~/", "~/*", "$HOME", "${HOME}", "$HOME/*", "/home", "/home/*", "/etc",
    "/etc/*",
    "/usr", "/usr/*", "/var", "/var/*", "/boot", "/boot/*", "/bin", "/bin/*", "/sbin", "/sbin/*",
    "/lib", "/lib/*", "/lib64", "/lib64/*", "/root", "/root/*", "/opt", "/opt/*", "/dev", "/dev/*",
    "/proc", "/sys", "/srv", "/srv/*", "/mnt", "/mnt/*",
}  # fmt: skip
_DISK_TOOLS = {"wipefs", "fdisk", "cfdisk", "sfdisk", "parted", "sgdisk", "mkswap", "blkdiscard"}
_POWER = {"shutdown", "reboot", "poweroff", "halt"}
_SYSTEMCTL_POWER = {"poweroff", "reboot", "halt", "kexec", "suspend", "hibernate", "hybrid-sleep"}


@dataclass(frozen=True)
class Verdict:
    reason: str | None

    @property
    def blocked(self) -> bool:
        return self.reason is not None


ALLOWED = Verdict(None)


def _tokens(segment: str) -> list[str]:
    try:
        return shlex.split(segment, posix=True)
    except ValueError:
        return segment.split()  # незакрытая кавычка: разбираем грубо, лучше перестраховаться


def _strip_wrappers(tokens: list[str]) -> list[str]:
    """Убирает sudo, env, nohup и подобное перед командой (с их опциями и VAR=значение)."""
    i = 0
    while i < len(tokens):
        name = tokens[i].rsplit("/", 1)[-1]
        if name in _WRAPPERS:
            i += 1
            while i < len(tokens) and (tokens[i].startswith("-") or "=" in tokens[i]):
                if tokens[i] in _WRAPPER_VALUE_OPTIONS:
                    i += 1  # значение опции
                i += 1
            continue
        if "=" in tokens[i] and not tokens[i].startswith(("-", "/")):
            i += 1  # присваивание переменной перед командой
            continue
        break
    return tokens[i:]


def _is_root_target(arg: str) -> bool:
    cleaned = arg.rstrip("/") or "/"
    return arg in _DANGEROUS_ROOTS or cleaned in _DANGEROUS_ROOTS or arg == "/."


def _recursive(flags: list[str]) -> bool:
    for flag in flags:
        if flag in {"--recursive"}:
            return True
        if (
            flag.startswith("-")
            and not flag.startswith("--")
            and ("r" in flag[1:] or "R" in flag[1:])
        ):
            return True
    return False


def _check_segment(tokens: list[str]) -> str | None:
    if not tokens:
        return None
    name = tokens[0].rsplit("/", 1)[-1]
    args = tokens[1:]
    flags = [a for a in args if a.startswith("-")]
    targets = [a for a in args if not a.startswith("-")]

    if "--no-preserve-root" in args:
        return "refusing to bypass the root protection"
    if name == "rm" and _recursive(flags) and any(_is_root_target(t) for t in targets):
        return "recursive delete of a system or home directory"
    if (
        name in {"chmod", "chown", "chgrp"}
        and _recursive(flags)
        and any(_is_root_target(t) for t in targets)
    ):
        return "recursive change of permissions on a system directory"
    if name == "dd" and any(a.startswith("of=/dev/") for a in args):
        return "writing straight to a disk device"
    if name.startswith("mkfs") or name in _DISK_TOOLS:
        return "formatting or partitioning a disk"
    if name == "shred" and any(t.startswith("/dev/") for t in targets):
        return "overwriting a disk device"
    if name in _POWER:
        return "shutting down or rebooting the server"
    if name == "init" and targets[:1] in (["0"], ["6"]):
        return "shutting down or rebooting the server"
    if name == "telinit" and targets[:1] in (["0"], ["6"]):
        return "shutting down or rebooting the server"
    if name == "systemctl" and any(t in _SYSTEMCTL_POWER for t in targets):
        return "shutting down or rebooting the server"
    if name == "iptables" or name == "ip6tables":
        if any(a in {"-F", "--flush"} for a in args) or ("-P" in args and "DROP" in args):
            return "changing the firewall in a way that can cut the connection"
    if name == "nft" and "flush" in targets and "ruleset" in targets:
        return "flushing the whole firewall"
    if name == "ufw" and targets[:1] in (["disable"], ["reset"]):
        return "switching the firewall off"
    if name in {"userdel", "deluser"}:
        return "deleting a user account"
    if name in {"kill", "killall", "pkill"} and (
        "-1" in args or targets[:1] == ["1"] or ("-9" in args and "1" in targets)
    ):
        return "killing every process or the init process"
    return None


def check_line(line: str) -> Verdict:
    """Решение по введённой строке: пропустить или запретить (с причиной для человека)."""
    text = line.strip()
    if not text:
        return ALLOWED
    if _FORK_BOMB.search(text):
        return Verdict("a fork bomb")
    if _REDIRECT_TO_DISK.search(text):
        return Verdict("writing straight to a disk device")
    if _PIPE_TO_SHELL.search(text):
        return Verdict(
            "piping text into a shell hides what will run: save the script and read it first"
        )
    for segment in _SPLIT.split(text):
        reason = _check_segment(_strip_wrappers(_tokens(segment)))
        if reason:
            return Verdict(reason)
    return ALLOWED
