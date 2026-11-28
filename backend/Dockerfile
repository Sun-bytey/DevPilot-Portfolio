FROM ghcr.io/astral-sh/uv:0.13.1 AS uv
FROM python:3.12.15-slim
COPY --from=uv /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy PROJECT_ROOT=/app
WORKDIR /app
COPY backend/pyproject.toml backend/uv.lock /app/backend/
RUN --mount=type=cache,target=/root/.cache/uv uv sync --project backend --frozen --no-dev --no-install-project
COPY backend/ /app/backend/
COPY scripts/ /app/scripts/
COPY evals/ /app/evals/
COPY samples/ /app/samples/
RUN --mount=type=cache,target=/root/.cache/uv uv sync --project backend --frozen --no-dev
EXPOSE 8103
CMD ["/app/backend/.venv/bin/uvicorn", "devpilot.main:app", "--host", "0.0.0.0", "--port", "8103"]
