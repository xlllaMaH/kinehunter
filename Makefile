SHELL := bash
.DEFAULT_GOAL := help

.PHONY: help install up up-real up-obs up-real-obs s3-env up-storage up-real-storage check-alerts ssh-keys up-hosts e2e-ssh e2e-downloads down logs lint lint-py lint-front fmt test test-py test-front front-install front-build front-dev api-gen migrate seed e2e e2e2 stop-worker-02 start-worker-02 certs certs-renew certs-server certs-server-renew up-server seed-server down-server

help: ## Показать список команд
	@grep -E '^[a-z0-9-]+:.*## ' $(MAKEFILE_LIST) | awk -F':.*## ' '{printf "  make %-16s %s\n", $$1, $$2}'

.env:
	cp .env.example .env
	@echo "Создан .env из .env.example — проверь значения."

install: ## Поставить зависимости (uv sync)
	uv sync

deploy/certs/server.crt:
	bash deploy/make-certs.sh

certs: deploy/certs/server.crt ## Самоподписанный сертификат для HTTPS (один раз, make up делает сам)

certs-renew: ## Выпустить новый сертификат взамен прежнего (потом make up пересоздаст nginx и агентов)
	bash deploy/make-certs.sh --force

up: .env deploy/certs/server.crt ## Поднять стенд и применить миграции (docker compose up -d --wait)
	docker compose up -d --wait
	@# up --wait не ждёт одноразовый migrate: ждём сами, код выхода миграции становится кодом make
	docker compose wait migrate

up-real: .env deploy/certs/server.crt ## Поднять стенд против настоящего kinescope.io (агенты с лимитом места 50 ГБ, см. docker-compose.real.yml)
	docker compose -f docker-compose.yml -f docker-compose.real.yml up -d --wait
	docker compose wait migrate

up-obs: .env deploy/certs/server.crt ## Стенд с метриками, логами и дашбордами (профиль observability: Prometheus, Loki, Alloy, Grafana)
	@grep -qE '^GRAFANA_ADMIN_PASSWORD=.{8,}' .env || { echo 'Добавь в .env строку GRAFANA_ADMIN_PASSWORD=<пароль не короче 8 символов> (вход в Grafana)'; exit 1; }
	docker compose --profile observability up -d --wait
	docker compose wait migrate

up-real-obs: .env deploy/certs/server.crt ## То же на настоящем kinescope.io (up-real + профиль observability)
	@grep -qE '^GRAFANA_ADMIN_PASSWORD=.{8,}' .env || { echo 'Добавь в .env строку GRAFANA_ADMIN_PASSWORD=<пароль не короче 8 символов> (вход в Grafana)'; exit 1; }
	docker compose -f docker-compose.yml -f docker-compose.real.yml --profile observability up -d --wait
	docker compose wait migrate

s3-env: ## Дописать в .env недостающие секреты хранилища Garage (значения не печатает; существующие строки не трогает)
	python scripts/s3_env.py

up-storage: .env deploy/certs/server.crt ## Стенд с хранилищем видео Garage (профиль storage; секреты: make s3-env)
	@for v in GARAGE_RPC_SECRET GARAGE_ADMIN_TOKEN S3_AGENT_KEY_ID S3_AGENT_SECRET S3_READ_KEY_ID S3_READ_SECRET; do grep -qE "^$$v=.+" .env || { echo "В .env нет $$v: выполни make s3-env"; exit 1; }; done
	docker compose --profile storage up -d --wait garage
	docker compose --profile storage run --rm --no-deps garage-init
	AGENT_S3_ENDPOINT=http://garage:3900 MOCK_REAL_CLIP_RATIO=$${MOCK_REAL_CLIP_RATIO:-0.5} docker compose --profile storage up -d --wait --scale garage-init=0
	docker compose wait migrate

up-real-storage: .env deploy/certs/server.crt ## То же на настоящем kinescope.io (up-real + профиль storage)
	@for v in GARAGE_RPC_SECRET GARAGE_ADMIN_TOKEN S3_AGENT_KEY_ID S3_AGENT_SECRET S3_READ_KEY_ID S3_READ_SECRET; do grep -qE "^$$v=.+" .env || { echo "В .env нет $$v: выполни make s3-env"; exit 1; }; done
	docker compose --profile storage up -d --wait garage
	docker compose --profile storage run --rm --no-deps garage-init
	AGENT_S3_ENDPOINT=http://garage:3900 docker compose -f docker-compose.yml -f docker-compose.real.yml --profile storage up -d --wait --scale garage-init=0
	docker compose wait migrate

# ---- Сервер (этап 12): весь стенд на одном сервере, агенты на других; см. docs/server-setup.md
SERVER_COMPOSE := docker compose -f docker-compose.yml -f docker-compose.server.yml --profile storage --profile observability

certs-server: ## Сертификат сервера с адресом из CERT_HOSTS в .env (если ещё нет)
	CERT_HOSTS="$$(grep -E '^CERT_HOSTS=' .env | cut -d= -f2-)" bash deploy/make-certs.sh

certs-server-renew: ## Выпустить сертификат сервера заново (потом make up-server пересоздаст nginx)
	CERT_HOSTS="$$(grep -E '^CERT_HOSTS=' .env | cut -d= -f2-)" bash deploy/make-certs.sh --force

up-server: ## Поднять стенд на сервере: Garage, Grafana, координатор, страница (без мока и встроенных агентов)
	bash deploy/server/preflight.sh
	$(SERVER_COMPOSE) up -d --wait garage
	$(SERVER_COMPOSE) run --rm --no-deps garage-init
	$(SERVER_COMPOSE) up -d --build --wait --scale garage-init=0
	$(SERVER_COMPOSE) wait migrate

seed-server: ## Создать роли и admin на сервере (пароль из ADMIN_PASSWORD в .env; агентов не создаёт; идемпотентно)
	set -a && . ./.env && set +a && $(SERVER_COMPOSE) run --rm --no-deps -e ADMIN_PASSWORD -e STAND_FILE=none coordinator python -m coordinator.seed

down-server: ## Остановить стенд на сервере (тома с данными сохраняются)
	$(SERVER_COMPOSE) down

check-alerts: ## Проверить правила тревог Prometheus и их тесты (promtool из образа Prometheus)
	docker compose --profile observability run --rm --no-deps --entrypoint sh -v "$(CURDIR)/deploy/prometheus:/p:ro" prometheus -c "promtool check rules /p/rules/alerts.yml && cd /p/tests && promtool test rules alerts_test.yml"

ssh-keys: ## Создать SSH-ключ координатора для демо-хостов (deploy/ssh/, вне git; существующий не трогает)
	@mkdir -p deploy/ssh
	@test -f deploy/ssh/id_ed25519 || ssh-keygen -q -t ed25519 -N "" -C "vd-coordinator-demo" -f deploy/ssh/id_ed25519
	@echo "ключ: deploy/ssh/id_ed25519 (публичный: deploy/ssh/id_ed25519.pub)"

up-hosts: ssh-keys ## Поднять демо-хосты host-01..03 для деплоя агента по SSH (профиль ssh-hosts)
	docker compose --profile ssh-hosts up -d --wait host-01 host-02 host-03

e2e-ssh: .env ssh-keys ## Приёмка этапа 9: деплой агентов на host-01..03 и задание на них (нужны make up-hosts и CREDENTIALS_KEY в .env); ARGS=--keep оставляет серверы
	MSYS_NO_PATHCONV=1 TARGET_BASE_URL= docker compose exec -T coordinator sh -c 'cat > /tmp/e2e_ssh.py' < scripts/e2e_ssh.py
	MSYS_NO_PATHCONV=1 TARGET_BASE_URL= docker compose exec -T coordinator sh -c 'cat > /tmp/e2e_key && chmod 600 /tmp/e2e_key' < deploy/ssh/id_ed25519
	MSYS_NO_PATHCONV=1 TARGET_BASE_URL= docker compose exec -T coordinator python /tmp/e2e_ssh.py $(ARGS); status=$$?; MSYS_NO_PATHCONV=1 TARGET_BASE_URL= docker compose exec -T coordinator rm -f /tmp/e2e_key /tmp/e2e_ssh.py; exit $$status

e2e-downloads: .env ## Приёмка страницы «Загрузки»: задание на моке, заливка в Garage, поиск и просмотр через nginx (нужен make up-storage)
	MSYS_NO_PATHCONV=1 TARGET_BASE_URL= docker compose exec -T coordinator sh -c 'cat > /tmp/e2e_downloads.py' < scripts/e2e_downloads.py
	MSYS_NO_PATHCONV=1 TARGET_BASE_URL= docker compose exec -T coordinator python /tmp/e2e_downloads.py; status=$$?; MSYS_NO_PATHCONV=1 TARGET_BASE_URL= docker compose exec -T coordinator rm -f /tmp/e2e_downloads.py; exit $$status

down: ## Остановить стенд (данные БД сохраняются)
	docker compose --profile observability --profile ssh-hosts --profile storage down

logs: ## Логи сервисов (Ctrl+C — выйти)
	docker compose logs -f --tail=100

lint: lint-py lint-front ## ruff + mypy + eslint + tsc (Python и фронт)

lint-py: ## ruff + mypy
	uv run ruff check .
	uv run ruff format --check .
	uv run mypy shared

# Зависимости фронта ставятся строго по package-lock.json и без install-скриптов пакетов
frontend/node_modules: frontend/package-lock.json
	cd frontend && npm ci --ignore-scripts
	@touch frontend/node_modules

front-install: frontend/node_modules ## Поставить зависимости фронта (npm ci --ignore-scripts)

lint-front: frontend/node_modules ## eslint + tsc --noEmit во фронте
	cd frontend && npm run lint
	cd frontend && npm run typecheck

fmt: ## Автоформатирование и автоисправления ruff
	uv run ruff check --fix .
	uv run ruff format .

test: test-py test-front ## Запустить тесты (Python и фронт)

test-py: ## pytest
	uv run pytest

test-front: frontend/node_modules ## vitest во фронте
	cd frontend && npm test

front-build: frontend/node_modules ## Собрать фронт (tsc + vite build) в frontend/dist
	cd frontend && npm run build

api-gen: frontend/node_modules ## Выгрузить OpenAPI координатора и пересоздать типы фронта (после правок API)
	cd coordinator && uv run python ../scripts/dump_openapi.py
	cd frontend && npm run api:gen

front-dev: frontend/node_modules ## Dev-сервер фронта на http://localhost:5173 (API через прокси на https://localhost:8443)
	cd frontend && npm run dev

migrate: .env ## Применить миграции Alembic (alembic upgrade head)
	set -a && . ./.env && set +a && cd coordinator && uv run alembic upgrade head

seed: .env ## Создать роли, admin и агентов из stand.yaml (идемпотентно)
	set -a && . ./.env && set +a && cd coordinator && STAND_FILE=../stand.yaml uv run python -m coordinator.seed

e2e: .env ## Итоговая проверка MVP-1 против поднятого стенда (make up && make seed)
	set -a && . ./.env && set +a && cd coordinator && uv run python ../scripts/e2e_mvp1.py

stop-worker-02: ## Обрушить worker-02 как отказ: SIGKILL без последнего progress, блок вернётся по истечении аренды
	docker compose kill worker-02

start-worker-02: .env ## Вернуть worker-02 после отказа (данные его тома сохраняются)
	docker compose up -d --wait worker-02



e2e2: .env ## Приёмка MVP-2 на стенде (5.26-5.31, минуты): make e2e2 ARGS="kill-agent storm"
	set -a && . ./.env && set +a && cd coordinator && uv run python ../scripts/e2e_mvp2.py $(ARGS)
