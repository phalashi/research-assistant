from __future__ import annotations

import asyncio
import json
from collections import defaultdict
from dataclasses import dataclass
from typing import Any

import asyncpg

from app.core.utils import format_ts
from app.db.pool import DatabasePool


@dataclass(frozen=True, slots=True)
class RunEvent:
    seq_id: int
    run_id: str
    event_type: str
    payload: dict[str, Any]
    created_at: str

    def to_sse_frame(self) -> str:
        """Format as a standard Server-Sent Event frame with `id:` for replay."""
        data = json.dumps(
            {
                "seq_id": self.seq_id,
                "run_id": self.run_id,
                "event_type": self.event_type,
                "payload": self.payload,
                "created_at": self.created_at,
            },
            separators=(",", ":"),
        )
        return f"id: {self.seq_id}\nevent: {self.event_type}\ndata: {data}\n\n"


class EventHub:
    """In-process pub/sub fan-out for live SSE subscribers."""

    def __init__(self, max_queue_size: int = 256) -> None:
        self._subscribers: dict[str, set[asyncio.Queue[RunEvent]]] = defaultdict(set)
        self._max_queue_size = max_queue_size

    def subscribe(self, run_id: str) -> asyncio.Queue[RunEvent]:
        queue: asyncio.Queue[RunEvent] = asyncio.Queue(maxsize=self._max_queue_size)
        self._subscribers[run_id].add(queue)
        return queue

    def unsubscribe(self, run_id: str, queue: asyncio.Queue[RunEvent]) -> None:
        subs = self._subscribers.get(run_id)
        if not subs:
            return
        subs.discard(queue)
        if not subs:
            self._subscribers.pop(run_id, None)

    def publish(self, event: RunEvent) -> None:
        for queue in list(self._subscribers.get(event.run_id, ())):
            if queue.full():
                try:
                    queue.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            try:
                queue.put_nowait(event)
            except asyncio.QueueFull:
                pass


def _decode_jsonb(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    return {}


class EventStore:
    """Append-only ``run_events`` store paired with live ``EventHub`` fan-out."""

    def __init__(self, db: DatabasePool, hub: EventHub) -> None:
        self._db = db
        self._hub = hub

    @property
    def hub(self) -> EventHub:
        return self._hub

    async def insert_in_tx(
        self,
        conn: asyncpg.Connection,
        *,
        run_id: str,
        event_type: str,
        payload: dict[str, Any] | None = None,
    ) -> RunEvent:
        """Insert a run event inside an existing transaction (caller publishes after commit)."""
        body = payload or {}
        row = await conn.fetchrow(
            """
            INSERT INTO run_events (run_id, event_type, payload_json)
            VALUES ($1, $2, $3::jsonb)
            RETURNING seq_id, run_id, event_type, payload_json, created_at;
            """,
            run_id,
            event_type,
            json.dumps(body, separators=(",", ":")),
        )
        assert row is not None
        return RunEvent(
            seq_id=int(row["seq_id"]),
            run_id=str(row["run_id"]),
            event_type=str(row["event_type"]),
            payload=_decode_jsonb(row["payload_json"]),
            created_at=format_ts(row["created_at"]) or "",
        )

    async def append(
        self,
        run_id: str,
        event_type: str,
        payload: dict[str, Any] | None = None,
    ) -> RunEvent:
        """Persist an event and immediately publish to live SSE subscribers."""
        async with self._db.pool.acquire() as conn:
            event = await self.insert_in_tx(
                conn, run_id=run_id, event_type=event_type, payload=payload
            )
        self._hub.publish(event)
        return event

    async def list_since(self, run_id: str, after_seq_id: int = 0) -> list[RunEvent]:
        """Fetch ordered historical events for a run after ``after_seq_id``."""
        async with self._db.pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT seq_id, run_id, event_type, payload_json, created_at
                FROM run_events
                WHERE run_id = $1 AND seq_id > $2
                ORDER BY seq_id ASC;
                """,
                run_id,
                after_seq_id,
            )
        return [
            RunEvent(
                seq_id=int(row["seq_id"]),
                run_id=str(row["run_id"]),
                event_type=str(row["event_type"]),
                payload=_decode_jsonb(row["payload_json"]),
                created_at=format_ts(row["created_at"]) or "",
            )
            for row in rows
        ]
