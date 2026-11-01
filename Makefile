SHELL := bash
.DEFAULT_GOAL := help

.PHONY: help install up down logs lint fmt test migrate seed job e2e

help: ## Показать список команд
	@grep -E '^[a-z-]+:.*## ' $(MAKEFILE_LIST) | awk -F':.*## ' '{printf "  make %-10s %s\n", $$1, $$2}'

.env:
	cp .env.example .env
	@echo "Создан .env из .env.example — проверь значения."

install: ## Поставить зависимости (uv sync)
	uv sync

up: .env ## Поднять стенд и применить миграции (docker compose up -d --wait)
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

job: .env ## Создать задание и блоки (временно): make job ARGS="--range [0,999]"
	set -a && . ./.env && set +a && cd coordinator && uv run python ../scripts/create_job.py $(ARGS)
