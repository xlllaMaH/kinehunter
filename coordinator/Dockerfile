FROM python:3.12-slim

COPY --from=ghcr.io/astral-sh/uv:0.13.1 /uv /usr/local/bin/uv

WORKDIR /app
ENV UV_FROZEN=1 UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy PATH="/app/.venv/bin:$PATH"

COPY pyproject.toml uv.lock .python-version ./
COPY shared/pyproject.toml shared/
COPY coordinator/pyproject.toml coordinator/
COPY agent/pyproject.toml agent/
COPY mock/pyproject.toml mock/
COPY shared/shared shared/shared
COPY coordinator/coordinator coordinator/coordinator
COPY coordinator/alembic.ini coordinator/
COPY coordinator/migrations coordinator/migrations
RUN uv sync --package vd-coordinator --no-dev

COPY agent/agent agent/agent
RUN uv build --package vd-agent --wheel --out-dir /app/agent-dist \
    && uv build --package vd-shared --wheel --out-dir /app/agent-dist \
    && uv export --package vd-agent --no-dev --no-emit-workspace --frozen \
       --format requirements-txt --output-file /app/agent-dist/requirements.txt \
    && rm -rf agent/agent

WORKDIR /app/coordinator
CMD ["alembic", "upgrade", "head"]
