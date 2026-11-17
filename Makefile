SHELL := bash
.DEFAULT_GOAL := help

.PHONY: help install up down logs lint fmt test migrate seed e2e e2e2 stop-worker-02 start-worker-02 certs certs-renew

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

down: ## Остановить стенд (данные БД сохраняются)
	docker compose down

logs: ## Логи сервисов (Ctrl+C — выйти)
	docker compose logs -f --tail=100

lint: ## ruff + mypy
	uv run ruff check .
	uv run ruff format --check .
	uv run mypy shared

fmt: ## Автоформатирование и автоисправления ruff
	uv run ruff check --fix .
	uv run ruff format .

test: ## Запустить тесты
	uv run pytest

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
