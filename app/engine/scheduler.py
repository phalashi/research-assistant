from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable
from datetime import timedelta
from typing import Any

from app.core.config import Settings
from app.core.utils import new_id, utc_now
from app.db.events import EventStore
from app.db.pool import DatabasePool

logger = logging.getLogger(__name__)


class ExecutionSlotScheduler:
    """Global max-2 concurrency scheduler backed by PostgreSQL execution_slots.

    Uses ``SELECT ... FOR UPDATE SKIP LOCKED`` to atomically claim free or
    lease-expired slots, renews heartbeats every ``SLOT_HEARTBEAT_SEC``,
    and reaps expired leases so crashed workers never permanently wedge a slot.
    """

    def __init__(
        self,
        *,
        settings: Settings,
        db: DatabasePool,
        event_store: EventStore,
        run_executor: Callable[[str], Awaitable[Any]],
        worker_id: str | None = None,
    ) -> None:
        self._settings = settings
        self._db = db
        self._event_store = event_store
        self._run_executor = run_executor
        self._worker_id = worker_id or new_id("wrk")
        self._wakeup = asyncio.Event()
        self._stop = asyncio.Event()
        self._loop_task: asyncio.Task[None] | None = None
        self._active_tasks: set[asyncio.Task[None]] = set()

    def notify(self) -> None:
        """Wake the scheduler immediately when a run is enqueued or a slot frees."""
        self._wakeup.set()

    async def start(self) -> None:
        if self._loop_task is not None:
            return
        self._stop.clear()
        self._loop_task = asyncio.create_task(self._scheduler_loop(), name="slot-scheduler")

    async def stop(self) -> None:
        self._stop.set()
        self._wakeup.set()
        if self._loop_task is not None:
            self._loop_task.cancel()
            try:
                await self._loop_task
            except asyncio.CancelledError:
                pass
            self._loop_task = None

        for task in list(self._active_tasks):
            task.cancel()
        if self._active_tasks:
            await asyncio.gather(*self._active_tasks, return_exceptions=True)
        self._active_tasks.clear()

    async def reap_expired_slots(self) -> list[int]:
        """Reclaim any execution slots whose lease_expires_at has elapsed."""
        reaped_slots: list[int] = []
        reaped_events: list[Any] = []
        async with self._db.pool.acquire() as conn:
            async with conn.transaction():
                expired = await conn.fetch(
                    """
                    SELECT slot_id, run_id, worker_id
                    FROM execution_slots
                    WHERE run_id IS NOT NULL
                      AND lease_expires_at IS NOT NULL
                      AND lease_expires_at <= NOW()
                    FOR UPDATE SKIP LOCKED;
                    """
                )
                for row in expired:
                    slot_id = int(row["slot_id"])
                    stale_run_id = str(row["run_id"])
                    await conn.execute(
                        """
                        UPDATE execution_slots
                        SET run_id = NULL,
                            worker_id = NULL,
                            claimed_at = NULL,
                            heartbeat_at = NULL,
                            lease_expires_at = NULL
                        WHERE slot_id = $1;
                        """,
                        slot_id,
                    )
                    err = {
                        "code": "SLOT_LEASE_EXPIRED",
                        "message": f"Worker lease expired on slot {slot_id}.",
                    }
                    updated_run = await conn.fetchval(
                        """
                        UPDATE research_runs
                        SET status = 'FAILED',
                            error_json = $2::jsonb,
                            completed_at = NOW(),
                            updated_at = NOW()
                        WHERE run_id = $1 AND status = 'RUNNING'
                        RETURNING run_id;
                        """,
                        stale_run_id,
                        json.dumps(err),
                    )
                    if updated_run is not None:
                        evt = await self._event_store.insert_in_tx(
                            conn,
                            run_id=stale_run_id,
                            event_type="RUN_FAILED",
                            payload=err,
                        )
                        reaped_events.append(evt)
                    reaped_slots.append(slot_id)

        for evt in reaped_events:
            self._event_store.hub.publish(evt)
        return reaped_slots

    async def claim_next_slot(self) -> tuple[int, str] | None:
        """Atomically claim one free slot for the oldest QUEUED run."""
        lease_until = utc_now() + timedelta(seconds=self._settings.SLOT_LEASE_SEC)
        claimed_event: Any = None

        async with self._db.pool.acquire() as conn:
            async with conn.transaction():
                slot_row = await conn.fetchrow(
                    """
                    SELECT slot_id
                    FROM execution_slots
                    WHERE run_id IS NULL
                    ORDER BY slot_id ASC
                    FOR UPDATE SKIP LOCKED
                    LIMIT 1;
                    """
                )
                if slot_row is None:
                    return None

                run_row = await conn.fetchrow(
                    """
                    SELECT run_id
                    FROM research_runs
                    WHERE status = 'QUEUED'
                    ORDER BY created_at ASC
                    FOR UPDATE SKIP LOCKED
                    LIMIT 1;
                    """
                )
                if run_row is None:
                    return None

                slot_id = int(slot_row["slot_id"])
                run_id = str(run_row["run_id"])

                await conn.execute(
                    """
                    UPDATE execution_slots
                    SET run_id = $2,
                        worker_id = $3,
                        claimed_at = NOW(),
                        heartbeat_at = NOW(),
                        lease_expires_at = $4
                    WHERE slot_id = $1;
                    """,
                    slot_id,
                    run_id,
                    self._worker_id,
                    lease_until,
                )
                await conn.execute(
                    """
                    UPDATE research_runs
                    SET status = 'RUNNING',
                        started_at = NOW(),
                        updated_at = NOW()
                    WHERE run_id = $1;
                    """,
                    run_id,
                )
                claimed_event = await self._event_store.insert_in_tx(
                    conn,
                    run_id=run_id,
                    event_type="SLOT_CLAIMED",
                    payload={"slot_id": slot_id, "worker_id": self._worker_id},
                )

        if claimed_event is not None:
            self._event_store.hub.publish(claimed_event)
        return slot_id, run_id

    async def _scheduler_loop(self) -> None:
        while not self._stop.is_set():
            try:
                await self.reap_expired_slots()
                while not self._stop.is_set():
                    claimed = await self.claim_next_slot()
                    if claimed is None:
                        break
                    slot_id, run_id = claimed
                    task = asyncio.create_task(
                        self._run_with_heartbeat(slot_id, run_id),
                        name=f"run-{run_id}",
                    )
                    self._active_tasks.add(task)
                    task.add_done_callback(self._active_tasks.discard)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Error in ExecutionSlotScheduler loop")

            self._wakeup.clear()
            try:
                await asyncio.wait_for(
                    self._wakeup.wait(),
                    timeout=self._settings.SCHEDULER_POLL_INTERVAL_SEC,
                )
            except TimeoutError:
                pass

    async def _heartbeat_loop(self, slot_id: int, run_id: str, done_evt: asyncio.Event) -> None:
        while not done_evt.is_set():
            try:
                await asyncio.wait_for(done_evt.wait(), timeout=self._settings.SLOT_HEARTBEAT_SEC)
                return
            except TimeoutError:
                pass
            lease_until = utc_now() + timedelta(seconds=self._settings.SLOT_LEASE_SEC)
            try:
                async with self._db.pool.acquire() as conn:
                    await conn.execute(
                        """
                        UPDATE execution_slots
                        SET heartbeat_at = NOW(),
                            lease_expires_at = $3
                        WHERE slot_id = $1 AND run_id = $2;
                        """,
                        slot_id,
                        run_id,
                        lease_until,
                    )
            except Exception:
                logger.exception("Failed to renew heartbeat for slot %s run %s", slot_id, run_id)

    async def _release_slot_fallback(self, slot_id: int, run_id: str) -> None:
        """Safety-net slot release in case a run failed before atomic finalization."""
        async with self._db.pool.acquire() as conn:
            await conn.execute(
                """
                UPDATE execution_slots
                SET run_id = NULL,
                    worker_id = NULL,
                    claimed_at = NULL,
                    heartbeat_at = NULL,
                    lease_expires_at = NULL
                WHERE slot_id = $1 AND run_id = $2;
                """,
                slot_id,
                run_id,
            )

    async def _run_with_heartbeat(self, slot_id: int, run_id: str) -> None:
        done_evt = asyncio.Event()
        hb_task = asyncio.create_task(
            self._heartbeat_loop(slot_id, run_id, done_evt),
            name=f"hb-{slot_id}-{run_id}",
        )
        try:
            await asyncio.wait_for(
                self._run_executor(run_id),
                timeout=self._settings.RUN_TIMEOUT_SEC,
            )
        except TimeoutError:
            logger.error("Run %s timed out on slot %s", run_id, slot_id)
            err = {
                "code": "RUN_TIMEOUT",
                "message": f"Run exceeded {self._settings.RUN_TIMEOUT_SEC}s limit.",
            }
            fail_evt: Any = None
            async with self._db.pool.acquire() as conn:
                async with conn.transaction():
                    await conn.execute(
                        """
                        UPDATE research_runs
                        SET status = 'FAILED',
                            error_json = $2::jsonb,
                            completed_at = NOW(),
                            updated_at = NOW()
                        WHERE run_id = $1 AND status = 'RUNNING';
                        """,
                        run_id,
                        json.dumps(err),
                    )
                    await conn.execute(
                        """
                        UPDATE execution_slots
                        SET run_id = NULL, worker_id = NULL, claimed_at = NULL,
                            heartbeat_at = NULL, lease_expires_at = NULL
                        WHERE slot_id = $1 AND run_id = $2;
                        """,
                        slot_id,
                        run_id,
                    )
                    fail_evt = await self._event_store.insert_in_tx(
                        conn, run_id=run_id, event_type="RUN_FAILED", payload=err
                    )
            if fail_evt is not None:
                self._event_store.hub.publish(fail_evt)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Unhandled error running %s on slot %s", run_id, slot_id)
        finally:
            done_evt.set()
            hb_task.cancel()
            try:
                await hb_task
            except asyncio.CancelledError:
                pass
            await self._release_slot_fallback(slot_id, run_id)
            self.notify()
