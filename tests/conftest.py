from __future__ import annotations

import os
from collections.abc import AsyncIterator

import httpx
import pytest
import pytest_asyncio

from app.core.config import Settings
from app.db.pool import DatabasePool
from app.main import create_app


def get_test_database_url() -> str:
    return os.environ.get(
        "TEST_DATABASE_URL",
        "postgresql://postgres:postgres@localhost:5432/research_assistant_test",
    )


@pytest.fixture
def test_settings() -> Settings:
    return Settings(
        DATABASE_URL=get_test_database_url(),
        RESET_DB_ON_STARTUP=True,
        ENABLE_BACKGROUND_WORKERS=False,
        SSE_KEEPALIVE_SEC=0.2,
        MAX_QUEUE_DEPTH=50,
    )


@pytest_asyncio.fixture
async def db_pool(test_settings: Settings) -> AsyncIterator[DatabasePool]:
    pool = DatabasePool(test_settings.DATABASE_URL, min_size=1, max_size=5)
    await pool.connect()
    await pool.apply_migrations()
    await pool.reset_database()
    try:
        yield pool
    finally:
        await pool.close()


@pytest_asyncio.fixture
async def client(test_settings: Settings) -> AsyncIterator[httpx.AsyncClient]:
    app = create_app(test_settings)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
            ac.app = app  # type: ignore[attr-defined]
            yield ac
