#!/usr/bin/env bash
# Offline verification: lint, types, tests, frontend typecheck + production build.
set -euo pipefail
cd "$(dirname "$0")/.."
uv run ruff check src tests
uv run mypy
uv run pytest -q
(cd frontend && pnpm install --frozen-lockfile && pnpm build)
echo "verify: OK"
