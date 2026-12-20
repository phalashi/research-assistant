from __future__ import annotations

from dataclasses import dataclass

from app.db.pool import DatabasePool


@dataclass(frozen=True, slots=True)
class BudgetSnapshot:
    searches_used: int
    searches_max: int
    fetches_used: int
    fetches_max: int
    fetch_failures: int
    fetch_failures_max: int

    @property
    def searches_remaining(self) -> int:
        return max(0, self.searches_max - self.searches_used)

    @property
    def fetches_remaining(self) -> int:
        if self.fetch_failures >= self.fetch_failures_max:
            return 0
        return max(0, self.fetches_max - self.fetches_used)


class AtomicBudgetGuard:
    """Race-free PostgreSQL budget guard for searches, fetches, and failure circuit breaker."""

    def __init__(
        self,
        db: DatabasePool,
        run_id: str,
        *,
        max_searches: int = 3,
        max_fetches: int = 3,
        max_fetch_failures: int = 3,
        refund_failed_fetches: bool = True,
    ) -> None:
        self._db = db
        self._run_id = run_id
        self._max_searches = max_searches
        self._max_fetches = max_fetches
        self._max_fetch_failures = max_fetch_failures
        self._refund_failed_fetches = refund_failed_fetches

    async def reserve_search(self) -> int | None:
        """Atomically reserve 1 search slot and return search_ordinal (1..3), or None."""
        async with self._db.pool.acquire() as conn:
            ordinal = await conn.fetchval(
                """
                UPDATE research_runs
                SET searches_used = searches_used + 1,
                    updated_at = NOW()
                WHERE run_id = $1
                  AND searches_used < $2
                RETURNING searches_used;
                """,
                self._run_id,
                self._max_searches,
            )
        return int(ordinal) if ordinal is not None else None

    async def reserve_fetch(self) -> bool:
        """Atomically reserve 1 external fetch slot before async I/O."""
        async with self._db.pool.acquire() as conn:
            val = await conn.fetchval(
                """
                UPDATE research_runs
                SET fetches_used = fetches_used + 1,
                    updated_at = NOW()
                WHERE run_id = $1
                  AND fetches_used < $2
                  AND fetch_failures < $3
                RETURNING fetches_used;
                """,
                self._run_id,
                self._max_fetches,
                self._max_fetch_failures,
            )
        return val is not None

    async def refund_fetch_on_failure(self) -> None:
        """Handle failed external fetch: refund fetch slot (if configured) & track failure cap.

        Never touches ``searches_used``.
        """
        async with self._db.pool.acquire() as conn:
            if self._refund_failed_fetches:
                await conn.execute(
                    """
                    UPDATE research_runs
                    SET fetches_used = GREATEST(0, fetches_used - 1),
                        fetch_failures = LEAST($2, fetch_failures + 1),
                        updated_at = NOW()
                    WHERE run_id = $1;
                    """,
                    self._run_id,
                    self._max_fetch_failures,
                )
            else:
                await conn.execute(
                    """
                    UPDATE research_runs
                    SET fetch_failures = LEAST($2, fetch_failures + 1),
                        updated_at = NOW()
                    WHERE run_id = $1;
                    """,
                    self._run_id,
                    self._max_fetch_failures,
                )

    async def get_snapshot(self) -> BudgetSnapshot:
        async with self._db.pool.acquire() as conn:
            row = await conn.fetchrow(
                """
                SELECT searches_used, fetches_used, fetch_failures
                FROM research_runs
                WHERE run_id = $1;
                """,
                self._run_id,
            )
        if row is None:
            raise RuntimeError(f"Run '{self._run_id}' not found.")
        return BudgetSnapshot(
            searches_used=int(row["searches_used"]),
            searches_max=self._max_searches,
            fetches_used=int(row["fetches_used"]),
            fetches_max=self._max_fetches,
            fetch_failures=int(row["fetch_failures"]),
            fetch_failures_max=self._max_fetch_failures,
        )
