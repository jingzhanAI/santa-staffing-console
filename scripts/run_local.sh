#!/usr/bin/env bash
# Run the API + UI locally without Docker.  ./scripts/run_local.sh  ->  http://127.0.0.1:8000
set -euo pipefail
cd "$(dirname "$0")/../backend"
uv sync --frozen
exec uv run uvicorn app.main:app --host 127.0.0.1 --port "${PORT:-8000}" "$@"
