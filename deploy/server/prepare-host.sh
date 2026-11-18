#!/usr/bin/env bash
# Подготовка сервера координатора (этап 12): Docker с compose, файрвол, ротация логов Docker.
# Запуск на чистом Ubuntu или Debian от root (или через sudo):
#
#   sudo bash deploy/server/prepare-host.sh
#
# Что делает (каждый шаг пропускается, если уже сделан):
#   1. ставит Docker Engine и плагин compose из официального репозитория Docker (download.docker.com),
#      если docker или compose не старше 2.24.6 (нужны теги !reset и !override в compose-файлах);
#   2. включает ротацию логов контейнеров (10 МБ x 3 файла): Alloy читает их, диск не растёт без края;
#   3. настраивает ufw: входящие запрещены, открыты только SSH (22) и HTTPS (443).
# Порты Postgres, Redis, Garage, Prometheus и Loki Docker и так не публикует наружу (см.
# docker-compose.server.yml), ufw здесь второй рубеж.
# DRY_RUN=1 только печатает шаги. FORCE_DOCKER_INSTALL=1 ставит Docker, даже если он уже есть. SSH_PORT меняет порт SSH, если он не 22.
set -euo pipefail

SSH_PORT="${SSH_PORT:-22}"
MIN_COMPOSE="2.24.6"
run() { if [[ "${DRY_RUN:-0}" == "1" ]]; then echo "+ $*"; else "$@"; fi; }
log() { echo "prepare-host: $*"; }

if [[ "${DRY_RUN:-0}" != "1" && "$(id -u)" -ne 0 ]]; then
  echo "prepare-host: запусти от root: sudo bash deploy/server/prepare-host.sh" >&2
  exit 1
fi

# 0. Инструменты для make и сертификата
run apt-get update
run apt-get install -y make git openssl curl

# 1. Docker и compose
compose_ok() {
  [[ "${FORCE_DOCKER_INSTALL:-0}" == "1" ]] && return 1
  command -v docker >/dev/null 2>&1 || return 1
  local have
  have="$(docker compose version --short 2>/dev/null || true)"
  have="${have#v}"
  [[ -n "$have" ]] && [[ "$(printf '%s\n%s\n' "$MIN_COMPOSE" "$have" | sort -V | head -n1)" == "$MIN_COMPOSE" ]]
}

if compose_ok; then
  log "docker и compose уже подходят ($(docker compose version --short))"
else
  . "${OS_RELEASE:-/etc/os-release}"
  case "${ID:-}" in
    ubuntu | debian) ;;
    *) echo "prepare-host: ожидается Ubuntu или Debian, а тут ${ID:-?}. Поставь Docker вручную." >&2; exit 1 ;;
  esac
  log "ставлю Docker из репозитория download.docker.com"
  run apt-get update
  run apt-get install -y ca-certificates curl gnupg
  run install -m 0755 -d /etc/apt/keyrings
  run curl -fsSL "https://download.docker.com/linux/${ID}/gpg" -o /etc/apt/keyrings/docker.asc
  run chmod a+r /etc/apt/keyrings/docker.asc
  arch="$(dpkg --print-architecture 2>/dev/null || echo amd64)"
  codename="${VERSION_CODENAME:-}"
  if [[ "${DRY_RUN:-0}" == "1" ]]; then
    echo "+ write /etc/apt/sources.list.d/docker.list (${ID} ${codename})"
  else
    echo "deb [arch=${arch} signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/${ID} ${codename} stable" \
      >/etc/apt/sources.list.d/docker.list
  fi
  run apt-get update
  run apt-get install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
  run systemctl enable --now docker
fi

# Пользователь, запустивший скрипт через sudo, попадает в группу docker и дальше запускает make
# без root (группа вступает в силу после нового входа по SSH)
if [[ -n "${SUDO_USER:-}" && "${SUDO_USER}" != "root" ]]; then
  log "добавляю ${SUDO_USER} в группу docker (войди по SSH заново, чтобы она заработала)"
  run usermod -aG docker "${SUDO_USER}"
fi

# 2. Ротация логов контейнеров
DAEMON=/etc/docker/daemon.json
if [[ -f "$DAEMON" ]] && grep -q '"max-size"' "$DAEMON"; then
  log "ротация логов Docker уже настроена"
elif [[ -f "$DAEMON" ]]; then
  log "в $DAEMON уже есть настройки: добавь log-opts max-size=10m, max-file=3 сам (файл не трогаю)"
else
  log "включаю ротацию логов Docker"
  if [[ "${DRY_RUN:-0}" == "1" ]]; then
    echo "+ write $DAEMON"
  else
    cat >"$DAEMON" <<'JSON'
{
  "log-driver": "json-file",
  "log-opts": { "max-size": "10m", "max-file": "3" }
}
JSON
    systemctl restart docker
  fi
fi

# 3. Файрвол: только SSH и HTTPS
if ! command -v ufw >/dev/null 2>&1; then
  run apt-get install -y ufw
fi
# SSH с ограничением частоты подключений (защита пароля от перебора) разрешаем до включения: иначе можно отрезать себя от сервера
run ufw limit "${SSH_PORT}/tcp"
run ufw allow 443/tcp
run ufw default deny incoming
run ufw default allow outgoing
run ufw --force enable
log "готово: открыты ${SSH_PORT}/tcp и 443/tcp"
