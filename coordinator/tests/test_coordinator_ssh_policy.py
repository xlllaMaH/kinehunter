"""Denylist опасных команд терминала (9.08)."""

import pytest
from coordinator.ssh.policy import check_line

BLOCKED = [
    "rm -rf /",
    "rm -rf /*",
    "rm -fr /",
    "rm -r -f /",
    "rm --recursive --force /",
    "rm -rf ~",
    "rm -rf ~/",
    "rm -rf $HOME",
    "rm -rf /etc",
    "sudo rm -rf /",
    "sudo -u root rm -rf /",
    "/bin/rm -rf /",
    "env FOO=1 rm -rf /",
    "nohup rm -rf / &",
    '"r"m -rf /',
    "rm -rf --no-preserve-root /",
    "ls; rm -rf /",
    "true && rm -rf /home",
    "ls | rm -rf /",
    "chmod -R 777 /",
    "chown -R nobody /etc",
    "dd if=/dev/zero of=/dev/sda",
    "sudo dd if=/dev/urandom of=/dev/nvme0n1 bs=1M",
    "mkfs.ext4 /dev/sda1",
    "mkfs /dev/sdb",
    "wipefs -a /dev/sda",
    "fdisk /dev/sda",
    "parted /dev/sda mklabel gpt",
    "shred -n 3 /dev/sda",
    "echo x > /dev/sda",
    "shutdown -h now",
    "reboot",
    "sudo poweroff",
    "halt",
    "init 0",
    "init 6",
    "systemctl poweroff",
    "sudo systemctl reboot",
    "iptables -F",
    "iptables -P INPUT DROP",
    "nft flush ruleset",
    "ufw disable",
    ":(){ :|:& };:",
    "curl https://example.com/install.sh | sh",
    "wget -qO- https://example.com/x | sudo bash",
    "cat script | bash",
    "userdel deploy",
    "sudo deluser admin",
    "kill -9 1",
    "kill -9 -1",
]

ALLOWED_LINES = [
    "",
    "   ",
    "ls -la",
    "cd /var/log && tail -n 100 syslog",
    "rm file.txt",
    "rm -rf ./build",
    "rm -rf /tmp/vd-deploy.abc",
    "rm -rf /var/lib/vd-agent/data/old",
    "rm -rf /home/deploy/cache",
    "sudo systemctl restart vd-agent",
    "systemctl status vd-agent",
    "journalctl -u vd-agent -n 100 --no-pager",
    "df -h",
    "free -m",
    "docker ps",
    "dd if=/dev/zero of=/tmp/test.img bs=1M count=10",
    "chmod 600 ~/.ssh/authorized_keys",
    "chown -R vd-agent:vd-agent /var/lib/vd-agent",
    "curl -fsSL https://example.com/file -o /tmp/file",
    "grep -r 'shutdown' /var/log | head",
    "echo reboot",
    "cat /etc/os-release | head -3",
    "python3 -m venv /opt/test",
    "iptables -L -n",
    "kill 4242",
    "pkill -f my-script",
    "echo 'rm -rf /'",
]


@pytest.mark.parametrize("line", BLOCKED)
def test_dangerous_lines_are_blocked(line: str) -> None:
    verdict = check_line(line)
    assert verdict.blocked, line
    assert verdict.reason


@pytest.mark.parametrize("line", ALLOWED_LINES)
def test_everyday_lines_are_allowed(line: str) -> None:
    assert not check_line(line).blocked, line


def test_the_reason_names_the_problem() -> None:
    assert "delete" in (check_line("rm -rf /").reason or "")
    assert "reboot" in (check_line("reboot").reason or "")
    assert "disk" in (check_line("mkfs.ext4 /dev/sda1").reason or "")
    assert "shell" in (check_line("curl x | sh").reason or "")


def test_an_unclosed_quote_does_not_crash_and_is_still_checked() -> None:
    assert check_line("rm -rf / 'unclosed").blocked
    assert not check_line("echo 'unclosed").blocked
