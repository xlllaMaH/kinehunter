#!/usr/bin/env bash
set -euo pipefail

NAME="${1:-}"
DOCKER=0
[[ "${2:-}" == "--docker" ]] && DOCKER=1

run() { if [[ "${DRY_RUN:-0}" == "1" ]]; then echo "+ $*"; else "$@"; fi; }
log() { echo "create-user: $*"; }

if [[ ! "$NAME" =~ ^[a-z][a-z0-9_-]{1,30}$ || "$NAME" == "root" ]]; then
  echo "usage: sudo bash create-user.sh <name> [--docker]   (name: a-z, 0-9, _ -, не root)" >&2
  exit 2
fi
if [[ -n "${2:-}" && "${2:-}" != "--docker" ]]; then
  echo "usage: sudo bash create-user.sh <name> [--docker]   (unknown option ${2})" >&2
  exit 2
fi
if [[ "${DRY_RUN:-0}" != "1" && "$(id -u)" -ne 0 ]]; then
  echo "create-user: запусти от root: sudo bash create-user.sh $NAME" >&2
  exit 1
fi

if id "$NAME" >/dev/null 2>&1; then
  log "пользователь $NAME уже есть, обновляю права"
else
  run adduser --disabled-password --gecos "" "$NAME"
fi

log "задай пароль для $NAME (ввод не виден, не короче 12 символов)"
run passwd "$NAME"

SUDOERS="/etc/sudoers.d/90-$NAME"
if [[ "${DRY_RUN:-0}" == "1" ]]; then
  echo "+ write $SUDOERS: $NAME ALL=(ALL) NOPASSWD:ALL"
else
  tmp="$(mktemp)"
  echo "$NAME ALL=(ALL) NOPASSWD:ALL" >"$tmp"
  chmod 440 "$tmp"
  if ! visudo -cf "$tmp" >/dev/null; then
    rm -f "$tmp"
    echo "create-user: visudo отклонил файл sudo" >&2
    exit 1
  fi
  install -m 440 -o root -g root "$tmp" "$SUDOERS"
  rm -f "$tmp"
fi

if [[ "$DOCKER" == "1" ]]; then
  if [[ "${DRY_RUN:-0}" != "1" ]] && ! getent group docker >/dev/null; then
    echo "create-user: нет группы docker: сначала sudo bash deploy/server/prepare-host.sh" >&2
    exit 1
  fi
  run usermod -aG docker "$NAME"
fi

log "готово: $NAME (sudo без пароля$([[ "$DOCKER" == "1" ]] && echo ', группа docker'))"
log "проверь с другого окна: ssh $NAME@<адрес сервера>, затем sudo -n true"
