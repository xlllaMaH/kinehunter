FROM python:3.12-slim

COPY --from=ghcr.io/astral-sh/uv:0.13.1 /uv /usr/local/bin/uv

WORKDIR /app
ENV UV_FROZEN=1 UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy PATH="/app/.venv/bin:$PATH"

# uv workspace требует pyproject всех участников, ставим только vd-mock
COPY pyproject.toml uv.lock .python-version ./
COPY shared/pyproject.toml shared/
COPY coordinator/pyproject.toml coordinator/
COPY agent/pyproject.toml agent/
COPY mock/pyproject.toml mock/
COPY mock/mock mock/mock
RUN uv sync --package vd-mock --no-dev

EXPOSE 8001
CMD ["uvicorn", "mock.main:app", "--host", "0.0.0.0", "--port", "8001"]
