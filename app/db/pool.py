from __future__ import annotations

import logging
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

import asyncpg

logger = logging.getLogger(__name__)

DEFAULT_MIGRATIONS_DIR = Path(__file__).resolve().parents[2] / "migrations"


def _normalize_asyncpg_dsn(raw_dsn: str) -> tuple[str, dict[str, Any]]:
    """Strip libpq-only query params (e.g. Neon's channel_binding) and map sslmode for asyncpg."""
    parsed = urlparse(raw_dsn)
    params = parse_qsl(parsed.query, keep_blank_values=True)
    kwargs: dict[str, Any] = {}
    cleaned_params: list[tuple[str, str]] = []
    for key, val in params:
        lower_k = key.lower()
        if lower_k == "channel_binding":
            continue
        if lower_k == "sslmode":
            if val.lower() in {"require", "verify-ca", "verify-full"}:
                kwargs["ssl"] = "require"
            continue
        cleaned_params.append((key, val))
    cleaned_dsn = urlunparse(parsed._replace(query=urlencode(cleaned_params, doseq=True)))
    return cleaned_dsn, kwargs


class DatabasePool:
    """Async PostgreSQL connection pool, migration runner, and programmatic reset."""

    def __init__(
        self,
        dsn: str,
        *,
        min_size: int = 2,
        max_size: int = 10,
    ) -> None:
        self._dsn = dsn
        self._min_size = min_size
        self._max_size = max_size
        self._pool: asyncpg.Pool | None = None

    @property
    def pool(self) -> asyncpg.Pool:
        if self._pool is None:
            raise RuntimeError("DatabasePool has not been initialized. Call connect() first.")
        return self._pool

    async def connect(self) -> None:
        if self._pool is not None:
            return
        dsn, extra_kwargs = _normalize_asyncpg_dsn(self._dsn)
        self._pool = await asyncpg.create_pool(
            dsn=dsn,
            min_size=self._min_size,
            max_size=self._max_size,
            **extra_kwargs,
        )

    async def close(self) -> None:
        if self._pool is not None:
            await self._pool.close()
            self._pool = None

    async def apply_migrations(self, migrations_dir: Path = DEFAULT_MIGRATIONS_DIR) -> list[str]:
        """Apply all unapplied numbered ``*.sql`` migrations in lexical order."""
        applied_now: list[str] = []
        async with self.pool.acquire() as conn:
            await conn.execute(
                """
                CREATE TABLE IF NOT EXISTS schema_migrations (
                    version TEXT PRIMARY KEY,
                    applied_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                );
                """
            )
            rows = await conn.fetch("SELECT version FROM schema_migrations;")
            already_applied = {str(row["version"]) for row in rows}

            for sql_file in sorted(migrations_dir.glob("*.sql")):
                version = sql_file.name
                if version in already_applied:
                    continue
                sql_text = sql_file.read_text(encoding="utf-8")
                async with conn.transaction():
                    await conn.execute(sql_text)
                    await conn.execute(
                        "INSERT INTO schema_migrations (version) VALUES ($1);",
                        version,
                    )
                applied_now.append(version)
                logger.info("Applied migration %s", version)

        return applied_now

    async def reset_database(self) -> None:
        """Programmatically wipe all application data and reset the 2 execution slots.

        Preserves the schema & migration history while restoring the empty-collection
        starting state cleanly on server startup or via scripts/reset_db.py.
        """
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                await conn.execute(
                    """
                    TRUNCATE TABLE
                        notification_outbox,
                        run_events,
                        run_articles,
                        run_searches,
                        passages,
                        url_aliases,
                        articles,
                        research_runs
                    RESTART IDENTITY CASCADE;
                    """
                )
                await conn.execute(
                    """
                    UPDATE execution_slots
                    SET run_id = NULL,
                        worker_id = NULL,
                        claimed_at = NULL,
                        heartbeat_at = NULL,
                        lease_expires_at = NULL;
                    """
                )
                await conn.execute(
                    """
                    INSERT INTO execution_slots (slot_id) VALUES (1), (2)
                    ON CONFLICT (slot_id) DO NOTHING;
                    """
                )
        logger.info("Database reset to clean empty state (2 free execution slots).")

    async def check_health(self) -> bool:
        """Verify PostgreSQL connectivity."""
        async with self.pool.acquire() as conn:
            val = await conn.fetchval("SELECT 1;")
            return val == 1
