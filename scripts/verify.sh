#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
uv lock --project backend --check
uv run --project backend ruff check backend/src backend/tests scripts
uv run --project backend ruff format --check backend/src backend/tests scripts
uv run --project backend mypy --config-file backend/pyproject.toml backend/src/devpilot
uv run --project backend python scripts/export_openapi.py
(cd frontend && npm run generate:api && npm run lint && npm run format:check && npm run build && npm run test)
uv run --project backend pytest backend/tests --cov --cov-config=backend/pyproject.toml --cov-report=term
