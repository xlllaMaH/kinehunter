FROM python:3.12-slim

COPY --from=ghcr.io/astral-sh/uv:0.13.1 /uv /usr/local/bin/uv

WORKDIR /app
ENV UV_FROZEN=1 UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy PATH="/app/.venv/bin:$PATH"

# uv workspace требует pyproject всех участников, ставим только vd-agent и его vd-shared
COPY pyproject.toml uv.lock .python-version ./
COPY shared/pyproject.toml shared/
COPY coordinator/pyproject.toml coordinator/
COPY agent/pyproject.toml agent/
COPY mock/pyproject.toml mock/
COPY shared/shared shared/shared
COPY agent/agent agent/agent
RUN uv sync --package vd-agent --no-dev

# Агент не нужен root: файлы пишутся только в STORAGE_PATH
RUN useradd --system --create-home agent && mkdir /data && chown agent /data
USER agent
CMD ["python", "-m", "agent"]
