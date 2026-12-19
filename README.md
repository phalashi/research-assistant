# Research Assistant

Evidence-grounded, Wikipedia-first Research Assistant built with FastAPI, PostgreSQL 16 (`asyncpg` + `tsvector` GIN full-text search + `FOR UPDATE SKIP LOCKED`), official `mcp` Python SDK, Server-Sent Events (SSE), and a transactional webhook outbox.

## Quickstart (Docker Compose)

```bash
cp .env.example .env   # add your LLM_API_KEY and TAVILY_API_KEY
docker compose up --build
```

## Local Development (Without Docker)

```bash
uv venv
uv pip install -e ".[dev]"
# Ensure PostgreSQL 16 is running and DATABASE_URL is set in .env
uvicorn app.main:app --reload --port 8000
```

### Resetting the Database
- **Programmatically on every server startup**: set `RESET_DB_ON_STARTUP=true` in `.env`. On boot, the FastAPI lifespan applies migrations and truncates all data tables while resetting the 2 `execution_slots` rows.
- **One-off CLI reset**: `python scripts/reset_db.py`
- **Docker volume reset**: `docker compose down -v`

### Testing & Linting
```bash
pytest
ruff check .
ruff format --check .
```
