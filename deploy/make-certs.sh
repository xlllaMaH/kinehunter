#!/usr/bin/env bash
# Самоподписанный сертификат для HTTPS внутри стенда (6.23). Запуск: make certs
#
# Кладёт в deploy/certs/ пару server.key (закрытый ключ, остаётся только у nginx) и server.crt
# (открытый, его же получают агенты и проверяют по нему сервер). Имена в сертификате: proxy (так
# агенты зовут nginx в сети compose), coordinator, localhost, 127.0.0.1. Срок 1 год.
# Повторный запуск ничего не делает, пока сертификат есть; make certs-renew выпускает новый.
set -euo pipefail

DIR="$(cd "$(dirname "$0")" && pwd)/certs"
mkdir -p "$DIR"

if [[ -f "$DIR/server.crt" && -f "$DIR/server.key" && "${1:-}" != "--force" ]]; then
  echo "certs: $DIR/server.crt already exists (use make certs-renew to replace it)"
  exit 0
fi

# Работаем из самой папки с относительными именами файлов: нативный openssl на Windows не
# понимает пути вида /c/..., которые отдаёт Git Bash. MSYS_NO_PATHCONV: не превращать /CN=... в
# путь.
cd "$DIR"
MSYS_NO_PATHCONV=1 openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes \
  -keyout server.key -out server.crt -days 365 \
  -subj "/CN=video-discovery-proxy" \
  -addext "subjectAltName=DNS:proxy,DNS:coordinator,DNS:localhost,IP:127.0.0.1" \
  -addext "basicConstraints=critical,CA:FALSE" \
  -addext "keyUsage=critical,digitalSignature" \
  -addext "extendedKeyUsage=serverAuth"
# Закрытый ключ читает только владелец; контейнер nginx работает от root и читает его всё равно
chmod 600 server.key || true
echo "certs: created $DIR/server.crt (valid 365 days); the key never leaves deploy/certs/"
