#!/usr/bin/env bash
# Создаёт .env для сервера со случайными секретами (этап 12). Запуск на сервере из корня репозитория:
#
#   bash deploy/server/init-env.sh frolteam.ru
#
# Значения секретов скрипт не печатает. Существующий .env не трогает: если он есть, скрипт ничего
# не делает и говорит об этом. Пароли admin и Grafana читай из файла, когда они понадобятся:
#   grep ADMIN_PASSWORD .env ; grep GRAFANA_ADMIN_PASSWORD .env
# Нужен только openssl. ENV_FILE меняет путь файла (по умолчанию .env).
set -euo pipefail

HOST="${1:-}"
if [[ ! "$HOST" =~ ^[A-Za-z0-9]([A-Za-z0-9.-]*[A-Za-z0-9])?$ ]]; then
  echo "usage: bash deploy/server/init-env.sh <domain-or-ip>   (for example frolteam.ru)" >&2
  exit 2
fi

FILE="${ENV_FILE:-.env}"
if [[ -e "$FILE" ]]; then
  echo "init-env: $FILE already exists, nothing changed"
  exit 0
fi

hex() { openssl rand -hex "$1"; }
token() { openssl rand -base64 36 | tr '+/' '-_' | tr -d '=\n'; }
fernet() { openssl rand -base64 32 | tr '+/' '-_' | tr -d '\n'; }

umask 077
{
  echo "# Сервер (этап 12), создан deploy/server/init-env.sh. Не публикуй, в git не попадает."
  echo "SERVER_URL=https://$HOST"
  echo "CERT_HOSTS=$HOST"
  echo "HTTPS_PORT=443"
  echo "COOKIE_SECURE=true"
  echo
  echo "POSTGRES_USER=videodisc"
  echo "POSTGRES_DB=videodisc"
  echo "POSTGRES_PASSWORD=$(token)"
  echo
  echo "JWT_SECRET=$(token)"
  echo "ADMIN_PASSWORD=$(token)"
  echo "AGENT_ENROLLMENT_KEY=$(token)"
  echo "CREDENTIALS_KEY=$(fernet)"
  echo "GRAFANA_ADMIN_PASSWORD=$(token)"
  echo
  echo "# Хранилище Garage: ключ агентов (чтение и запись) и ключ координатора (только чтение)"
  echo "GARAGE_RPC_SECRET=$(hex 32)"
  echo "GARAGE_ADMIN_TOKEN=$(token)"
  echo "S3_AGENT_KEY_ID=GK$(hex 12)"
  echo "S3_AGENT_SECRET=$(hex 32)"
  echo "S3_READ_KEY_ID=GK$(hex 12)"
  echo "S3_READ_SECRET=$(hex 32)"
  echo "S3_BUCKET=videos"
  echo "# потолок бакета, ГБ: диск сервера 120 ГБ, остальное занимают система, образы, Postgres, логи"
  echo "S3_BUCKET_MAX_GB=80"
  echo
  echo "# Порог свободного места агента, МБ: ниже него блоки ему не выдаются"
  echo "MIN_FREE_SPACE_MB=4000"
} >"$FILE"
chmod 600 "$FILE"
echo "init-env: created $FILE for https://$HOST (secrets are random and not printed)"
