#!/usr/bin/env bash
# Подготовка сервера агента (этап 12): Python 3.12 с venv и ffmpeg, файрвол. Запуск на wrk-node-*
# от root один раз ДО «Развернуть» на странице «Серверы»:
#
#   sudo bash prepare-worker.sh
#
# (файл можно скопировать на сервер или выполнить через scp/терминал страницы «Серверы»).
# Агент только ходит наружу (к координатору по HTTPS и к настоящему сайту), входящие ему не нужны,
# кроме SSH и порта метрик 9101: его открывает только для сервера координатора, чтобы графики
# Grafana по агентам работали:
#
#   sudo MASTER_IP=<адрес mst-node> bash prepare-worker.sh
#
# Без MASTER_IP порт 9101 закрыт. DRY_RUN=1 печатает шаги. SSH_PORT меняет порт SSH.
set -euo pipefail

SSH_PORT="${SSH_PORT:-22}"
run() { if [[ "${DRY_RUN:-0}" == "1" ]]; then echo "+ $*"; else "$@"; fi; }
log() { echo "prepare-worker: $*"; }

if [[ "${DRY_RUN:-0}" != "1" && "$(id -u)" -ne 0 ]]; then
  echo "prepare-worker: запусти от root: sudo bash prepare-worker.sh" >&2
  exit 1
fi

MASTER_IP="${MASTER_IP:-}"
if [[ -n "$MASTER_IP" && ! "$MASTER_IP" =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
  echo "prepare-worker: MASTER_IP должен быть IPv4-адресом сервера координатора, а не $MASTER_IP" >&2
  exit 2
fi

run apt-get update
# python3-venv и ffmpeg нужны агенту; curl для проверок
run apt-get install -y python3-venv ffmpeg curl ufw

if command -v python3.12 >/dev/null 2>&1 || [[ "${DRY_RUN:-0}" == "1" ]]; then
  log "python3.12 есть"
else
  ver="$(python3 -c 'import sys; print("%d.%d" % sys.version_info[:2])' 2>/dev/null || echo "нет")"
  echo "prepare-worker: нужен Python 3.12, на сервере $ver. На Ubuntu 24.04 и Debian 13 он есть из коробки;" >&2
  echo "на более старой системе поставь python3.12 (например, из PPA deadsnakes) и python3.12-venv." >&2
  exit 1
fi

run ufw limit "${SSH_PORT}/tcp"
# метрики агента видит только сервер координатора (Prometheus ходит за ними сам)
if [[ -n "$MASTER_IP" ]]; then
  run ufw allow from "$MASTER_IP" to any port 9101 proto tcp
fi
run ufw default deny incoming
run ufw default allow outgoing
run ufw --force enable
log "готово: python3.12, ffmpeg, входящие закрыты кроме ${SSH_PORT}/tcp${MASTER_IP:+ и 9101/tcp для $MASTER_IP}"
