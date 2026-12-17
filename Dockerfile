# syntax=docker/dockerfile:1
# Build context = repo root (the image needs backend/ and data/clean/).

# ---- builder: resolve dependencies from the lockfile into a venv --------------------------------
FROM python:3.12-slim AS builder
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never PIP_NO_CACHE_DIR=1
RUN pip install uv
WORKDIR /app/backend
COPY backend/pyproject.toml backend/uv.lock backend/.python-version ./
RUN uv sync --frozen --no-dev --no-install-project

# ---- runtime ------------------------------------------------------------------------------------
FROM python:3.12-slim
ENV PATH="/app/backend/.venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 \
    DATABASE_PATH=/data/santa.sqlite \
    CLEAN_DATA_DIR=/app/data/clean
RUN useradd --system --uid 10001 --home-dir /app santa && mkdir -p /data && chown santa /data
WORKDIR /app/backend
COPY --from=builder /app/backend/.venv ./.venv
COPY backend/app ./app
COPY data/clean /app/data/clean
COPY data/scenario /app/data/scenario
USER santa
VOLUME /data
EXPOSE 8000
HEALTHCHECK --interval=15s --timeout=3s --start-period=10s --retries=3 \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/api/health', timeout=2).status == 200 else 1)"
# One worker on purpose: SQLite + a single guarded connection. Scale up by moving to Postgres first.
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
