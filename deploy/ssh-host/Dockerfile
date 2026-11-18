# Демо-хост для деплоя агента по SSH (9.01): контейнер, который ведёт себя как маленький сервер:
# systemd как PID 1, sshd, Python и ffmpeg. Пользователь `deploy` входит по ключу и может `sudo`
# без пароля: деплой ставит systemd-юнит и пользователя агента. Только для учебного стенда,
# профиль compose `ssh-hosts`.
FROM python:3.12-slim

# ffmpeg нужен агенту для склейки HLS: статический бинарник из закреплённого образа (как в agent/Dockerfile)
COPY --from=mwader/static-ffmpeg:7.1.1@sha256:11a44711684c0b9f754c047dcd64235b8b52deab251bd0e0a86f22faa160749c /ffmpeg /usr/local/bin/ffmpeg

RUN apt-get update \
    && apt-get install -y --no-install-recommends systemd systemd-sysv openssh-server sudo \
    && rm -rf /var/lib/apt/lists/* \
    # лишние службы systemd в контейнере не нужны и мешают запуску
    && systemctl mask systemd-logind.service getty.target console-getty.service \
       systemd-update-utmp.service systemd-tmpfiles-setup-dev.service sys-kernel-config.mount \
    # ключи хоста создаются при первом запуске каждого контейнера: у хостов разные отпечатки
    && rm -f /etc/ssh/ssh_host_* \
    && useradd --create-home --shell /bin/bash deploy \
    && echo 'deploy ALL=(ALL) NOPASSWD:ALL' > /etc/sudoers.d/deploy \
    && chmod 0440 /etc/sudoers.d/deploy \
    && mkdir -p /run/sshd

COPY deploy/ssh-host/sshd_config /etc/ssh/sshd_config.d/10-demo-host.conf
COPY deploy/ssh-host/ssh-hostkeys.service /etc/systemd/system/ssh-hostkeys.service
RUN systemctl enable ssh-hostkeys.service ssh.service

STOPSIGNAL SIGRTMIN+3
CMD ["/lib/systemd/systemd"]
