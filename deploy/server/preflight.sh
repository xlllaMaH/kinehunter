#!/usr/bin/env bash
# Проверка перед `make up-server` (этап 12): .env полон, сертификат выпущен для адреса сервера.
# Значения секретов не печатает. Выход 1 с понятным сообщением, если что-то не так.
set -euo pipefail

ENV_FILE="${ENV_FILE:-.env}"
CERT="${CERT_FILE:-deploy/certs/server.crt}"

fail() { echo "preflight: $*" >&2; exit 1; }

[[ -f "$ENV_FILE" ]] || fail "нет $ENV_FILE: выполни bash deploy/server/init-env.sh <адрес сервера>"

value() { grep -E "^$1=" "$ENV_FILE" | tail -n1 | cut -d= -f2- || true; }

for name in POSTGRES_USER POSTGRES_PASSWORD POSTGRES_DB JWT_SECRET ADMIN_PASSWORD \
  AGENT_ENROLLMENT_KEY CREDENTIALS_KEY GRAFANA_ADMIN_PASSWORD SERVER_URL \
  GARAGE_RPC_SECRET GARAGE_ADMIN_TOKEN S3_AGENT_KEY_ID S3_AGENT_SECRET S3_READ_KEY_ID S3_READ_SECRET; do
  [[ -n "$(value "$name")" ]] || fail "в $ENV_FILE пусто или нет $name"
done

# Без адреса сайта в .env пустое поле в форме «Добавить сервер» дало бы агенту мок (его на сервере нет)
for name in AGENT_TARGET_BASE_URL AGENT_ALLOWED_TARGET_HOSTS; do
  [[ -n "$(value "$name")" ]] || fail "в $ENV_FILE нет $name. Допиши: AGENT_TARGET_BASE_URL=https://kinescope.io и AGENT_ALLOWED_TARGET_HOSTS=kinescope.io,*.kinescopecdn.net (и по желанию AGENT_DOWNLOAD_MAX_HEIGHT=144, AGENT_STORAGE_LIMIT_MB=18000, AGENT_MIN_FREE_SPACE_MB=4000)"
done

[[ "$(value ADMIN_PASSWORD)" != "change-me" ]] || fail "ADMIN_PASSWORD это заглушка из .env.example"
[[ "$(value POSTGRES_PASSWORD)" != "change-me" ]] || fail "POSTGRES_PASSWORD это заглушка"
[[ "$(value JWT_SECRET | wc -c)" -ge 33 ]] || fail "JWT_SECRET короче 32 символов"
[[ "$(value GRAFANA_ADMIN_PASSWORD | wc -c)" -ge 9 ]] || fail "GRAFANA_ADMIN_PASSWORD короче 8 символов"

url="$(value SERVER_URL)"
[[ "$url" =~ ^https://[A-Za-z0-9.-]+$ ]] || fail "SERVER_URL должен быть вида https://адрес без порта и слэша"
host="${url#https://}"

[[ -f "$CERT" ]] || fail "нет сертификата $CERT: выполни CERT_HOSTS=$host make certs"
san="$(openssl x509 -in "$CERT" -noout -ext subjectAltName)"
if [[ "$host" =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
  want="IP Address:$host"
else
  want="DNS:$host"
fi
grep -qF "$want" <<<"$san" || fail "в сертификате нет $host: выполни CERT_HOSTS=$host make certs-renew"
echo "preflight: ok ($host)"
