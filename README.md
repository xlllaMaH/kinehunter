# Распределённый поиск и скачивание видео

Лабораторная работа №1. Координатор раздаёт агентам блоки числовых id, агенты проверяют
страницы видео, скачивают найденное и отчитываются. Разработка и тесты идут против мока
Kinescope; переход на настоящий kinescope.io запланирован отдельным блоком после MVP-1.

Подробный план по задачам: [PLAN.md](PLAN.md). Принятые решения и приёмы работы живут в
`CONTEXT.md` (локальный файл разработчика, в репозиторий не входит).

## Как это устроено

```
                       ┌────────────────────────────┐
  curl / (будущий UI)  │        координатор         │   PostgreSQL: задания, блоки,
 ────────────────────▶ │  FastAPI, /health, /api/…  │──▶ элементы, загрузки, журнал
                       │  выдаёт блоки в аренду     │   Redis: живое состояние агентов,
                       └─────────────▲──────────────┘   ключи идемпотентности
                                     │ HTTP (агент сам ходит к координатору)
                  register · heartbeat · lease · progress · complete · downloads
                                     │
                       ┌─────────────┴──────────────┐
                       │          агент(ы)          │   проверяет id по манифесту,
                       │  лимитер RPS, N потоков    │──▶ читает страницу, качает видео
                       └────────────────────────────┘          │
                                                               ▼
                                              мок Kinescope (позже и настоящий сайт)
```

- **Блок** это отрезок id (например, 1000 штук). Координатор выдаёт его агенту в аренду через
  `SELECT … FOR UPDATE SKIP LOCKED`; heartbeat продлевает аренду, а пропавший агент теряет блок.
- **At-least-once и идемпотентность:** любой запрос агента можно повторить (`idempotency_key`,
  `INSERT … ON CONFLICT`). Статус элемента не откатывается назад.
- **Агенты не ходят в базу и Redis**, только к координатору по HTTP и к цели.
- **Цель запросов** ограничена списком `ALLOWED_TARGET_HOSTS` (по умолчанию только `mock`), а
  потолок RPS зашит в код (`shared/shared/config.py`): 100 для мока, 50 для любого другого хоста.
  Настоящий сайт включается явно в `.env` (см. `.env.example`). 401 и 403 не обходятся: статус `forbidden`.

## Быстрый старт

Нужны Docker, [uv](https://docs.astral.sh/uv/), GNU Make и Python 3.12.

```bash
make install                  # зависимости (uv sync)
make up                       # сертификат, postgres, redis, миграции, координатор, nginx, мок, агенты
curl --cacert deploy/certs/server.crt https://localhost:8443/health
                              # {"status":"ok","postgres":"ok","redis":"ok"}
```

`make up` сам создаёт `.env` из `.env.example` и самоподписанный сертификат в `deploy/certs/`
(`make certs`). Перед запуском смените в `.env` `POSTGRES_PASSWORD`, `ADMIN_PASSWORD`,
`AGENT_ENROLLMENT_KEY` и задайте `JWT_SECRET` (не короче 32 случайных символов, значение-заглушка
из `.env.example` координатор не принимает). Если порт 5432 на вашей машине занят, поставьте
`POSTGRES_PORT=5433` и при запуске скриптов вне Docker укажите тот же порт в `DATABASE_URL`.

### Веб-интерфейс

После `make up` и `make seed` откройте https://localhost:8443 и войдите как `admin` (пароль из
`ADMIN_PASSWORD`). Браузер предупредит о самоподписанном сертификате: добавьте
`deploy/certs/server.crt` в доверенные или продолжите вручную. Фронт и API живут на одном адресе.

Страницы: Дашборд (живые цифры, пауза и стоп), Задания (список, создание, карточка с лимитами и
агентами), Агенты, Результаты (фильтры, CSV, повтор ошибочных), События, Аудит (только admin).
Кнопки скрываются по роли, но права проверяет сервер. Работа над самим фронтом:
`make front-dev` (http://localhost:5173, запросы к API идут через прокси на стенд),
`make api-gen` после правок API, `make front-build` для проверки сборки. Правки фронта попадают
на стенд так: `docker compose build web && docker compose up -d web`.

### Прогнать задание

```bash
make seed                                                  # роли, admin, три агента из stand.yaml
# вход (cookie access_token, httpOnly, и csrf_token); на изменяющих запросах нужен заголовок
# X-CSRF-Token со значением cookie csrf_token
CURL='curl --cacert deploy/certs/server.crt -b jar -c jar'
$CURL -X POST https://localhost:8443/api/auth/login -H 'Content-Type: application/json' \
  -d '{"username":"admin","password":"<ADMIN_PASSWORD>"}'
$CURL -X POST https://localhost:8443/api/jobs -H 'Content-Type: application/json' \
  -H "X-CSRF-Token: $(awk '$6=="csrf_token"{print $7}' jar)" \
  -d '{"name":"demo","range_start":0,"range_end":999,"chunk_size":100,"autostart":true}'
make logs                                                  # агент берёт блоки и проверяет id
```

Агент `worker-01` (16 потоков) возьмёт блоки, проверит каждый id по манифесту мока и отправит
результаты. Состояние видно в базе (`items`, `range_chunks`) и в статистике мока:

```bash
curl localhost:8001/_admin/stats            # сколько раз запрошен каждый id
curl localhost:8001/_admin/expected/16      # эталон мока для id 16 (исход, название, sha256)
```

Диапазоны задаются так: `[A,B]` включительно, `[A,]` и просто `A` до бесконечности,
пусто это `[0,]`; можно `--from A --to B`.

## Команды

| Команда | Что делает |
| --- | --- |
| `make help` | список команд |
| `make install` | поставить зависимости |
| `make up` / `make down` | поднять стенд (с миграциями) / остановить, данные БД сохраняются |
| `make up-obs` / `make up-real-obs` | то же с метриками, логами и дашбордами (профиль `observability`), на моке / на настоящем сайте |
| `make check-alerts` | проверить правила тревог Prometheus и их тесты (promtool) |
| `make logs` | логи сервисов |
| `make migrate` | применить миграции Alembic |
| `make seed` | роли, пользователь admin, агенты из `stand.yaml` (идемпотентно) |
| `make e2e` | итоговая проверка MVP-1: задание 0–999 против поднятого стенда, сверка файлов с эталоном мока |
| `make e2e2 ARGS="kill-agent storm"` | приёмка MVP-2 на стенде (минуты): все три агента, убитый агент, обрывы загрузок, шторм 429, заполненный диск, рестарт координатора; без `ARGS` все сценарии |
| `make stop-worker-02` / `make start-worker-02` | обрушить агента как отказ (SIGKILL) и вернуть |
| `make lint` | ruff и mypy (строгий режим для `shared`), eslint и tsc для фронта |
| `make fmt` | автоформатирование |
| `make test` | все тесты: pytest и vitest (отдельно `make test-py`, `make test-front`) |
| `make front-dev` / `make front-build` | dev-сервер фронта / сборка фронта |
| `make api-gen` | выгрузить OpenAPI координатора и пересоздать типы фронта |

## Сервисы и порты

| Сервис | Порт на хосте | Что это |
| --- | --- | --- |
| `proxy` (nginx) | 8443 (`HTTPS_PORT`) | единственный вход снаружи: HTTPS с самоподписанным сертификатом; `/api`, `/openapi.json`, `/health`, `/docs` идут в координатор, остальное во фронт |
| `web` (nginx) | нет (только внутри сети) | собранный фронт (React), страницы отдаёт только `proxy` |
| `coordinator` | нет (только внутри сети) | API; агенты ходят к нему через `proxy` по HTTPS и верят ровно его сертификату |
| `mock-origin` | 8001 (`MOCK_PORT`) | двойник Kinescope: страницы, HLS, служебные `/_admin/*`, сценарии сбоев |
| `toxiproxy` | 8474 (`TOXIPROXY_PORT`, только localhost) | сетевые сбои между агентами и моком; для агентов он и есть хост `mock` |
| `postgres` | `POSTGRES_PORT` | источник истины |
| `redis` | `REDIS_PORT` | живое состояние и идемпотентность |
| `worker-01`, `worker-02`, `worker-03` | нет | агенты (16, 32 и 64 потока), у каждого свой том; worker-03 пишет в tmpfs 500 МБ |

Агенты ходят на мок через Toxiproxy: worker-01 на `mock:8101`, worker-02 на `mock:8102`, worker-03
на `mock:8103` (прокси описаны в `deploy/toxiproxy.json`). Не задавайте `TARGET_BASE_URL=http://mock:8001`
в `.env`: это обходит прокси. Сетевой сбой одному агенту, например задержка 700 мс:

```
curl -X POST localhost:8474/proxies/worker-01/toxics -H 'Content-Type: application/json'   -d '{"name":"slow","type":"latency","attributes":{"latency":700}}'
curl -X DELETE localhost:8474/proxies/worker-01/toxics/slow
```

Сбои самого мока включаются сценарием: `curl -X PUT localhost:8001/_admin/scenario -H 'Content-Type:
application/json' -d '{"scenario":"flaky_5xx"}'` (`normal`, `rate_limit_storm`, `flaky_5xx`, `slow_network`).
Запросы по агентам видно в `localhost:8001/_admin/stats` (поле `workers`).

## Метрики, логи и дашборды

Профиль compose `observability` (`make up-obs`; обычный `make up` и тесты его не поднимают):
Prometheus, Loki, Grafana Alloy, Grafana и node_exporter у каждого агента. Образы закреплены по digest,
телеметрия наружу выключена, данные хранятся 7 суток (Prometheus ещё и не больше 5 ГБ).

| Сервис | Порт на хосте | Что это |
| --- | --- | --- |
| `grafana` | 127.0.0.1:3000 (`GRAFANA_PORT`) | дашборды «Задание», «Агенты», «Логи» (папка «Стенд»); вход `admin` и пароль `GRAFANA_ADMIN_PASSWORD` из `.env` |
| `prometheus` | 127.0.0.1:9090 (`PROMETHEUS_PORT`) | метрики и тревоги (`/alerts`); правила в `deploy/prometheus/rules` |
| `loki`, `alloy`, `node-exporter-01..03` | нет | логи (Alloy читает контейнеры стенда через сокет Docker только для чтения), метрики хоста |

`/metrics` координатора и агентов доступны только внутри сети compose; через прокси на 8443 `/metrics`
отдаёт 404. Строка `GRAFANA_ADMIN_PASSWORD=...` (не короче 8 символов) нужна в `.env` один раз, пример в
`.env.example`. Что в логах нет секретов, проверяет `uv run python scripts/check_log_secrets.py`.

## Структура репозитория

```
shared/        протокол агента и координатора (Pydantic), статусы, защита целей
coordinator/   FastAPI, модели SQLAlchemy, репозитории, миграции Alembic, seed
agent/         клиент координатора, регистрация, heartbeat, ресурсы, проверка id, цикл блоков
mock/          двойник Kinescope: детерминированный каталог, HLS, статистика, эталоны
frontend/      веб-интерфейс: Vite, React, TypeScript, Mantine; Dockerfile со сборкой в nginx
scripts/       приёмочные прогоны на стенде (e2e_mvp1.py, e2e_mvp2.py), выгрузка OpenAPI
deploy/        конфиги метрик (этап 8)
stand.yaml     описание агентов стенда: имена, потоки, лимиты
```

Монорепозиторий на `uv workspace` (`shared`, `mock`, `coordinator`, `agent`).

## Тесты и проверки

```bash
make lint
make test                     # интеграционные тесты поднимают Postgres и Redis через Docker
uv run pytest -m "not integration"   # только быстрые, без Docker
```

Интеграционные тесты (`-m integration`) пропускаются, если Docker недоступен. Главная проверка
этапа 4: настоящий агент против настоящего координатора и мока, результаты сверяются с
эталоном мока по каждому id, а статистика мока показывает, что дублей запросов нет.

## Правила разработки

- Работа идёт по [PLAN.md](PLAN.md): одна задача за раз, у каждой свой коммит
  `type(ID): summary` на английском (например, `feat(4.06): …`).
- Ветка на блок задач (`feat/stage-N-…`), в `master` только через pull request, merge-коммитом.
- Перед PR `make lint` и `make test` должны проходить без замечаний.
- Секреты только через переменные окружения или Docker secrets: не в коде, логах и ответах API.

## Статус

Готовы этапы 0–3 (каркас, мок, модели и миграции, координатор и API агента) и часть этапа 4
(каркас агента, проверка id, рабочий цикл). Дальше скачивание файлов, затем переход на
настоящий Kinescope. Актуальное состояние всегда в первой строке раздела «Текущее состояние»
файла [PLAN.md](PLAN.md).
