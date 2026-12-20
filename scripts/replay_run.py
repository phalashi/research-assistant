from __future__ import annotations

import asyncio
import json
import sys

from app.core.config import Settings
from app.db.events import EventHub, EventStore
from app.db.pool import DatabasePool


async def _replay(run_id: str) -> int:
    settings = Settings()
    db = DatabasePool(settings.DATABASE_URL)
    await db.connect()
    try:
        async with db.pool.acquire() as conn:
            row = await conn.fetchrow("SELECT * FROM research_runs WHERE run_id = $1;", run_id)
        if row is None:
            print(f"Run '{run_id}' not found.", file=sys.stderr)
            return 1

        event_store = EventStore(db, EventHub())
        events = await event_store.list_since(run_id, after_seq_id=0)

        print(f"=== Replay Trace for {run_id} ===")
        print(
            f"Question: {row['question']}\n"
            f"Session:  {row['session_id'] or '(stateless)'}\n"
            f"Status:   {row['status']} | Model: {row['llm_model']} | "
            f"Turns: {row['turns_used']} | Searches: {row['searches_used']}/3 | "
            f"Fetches: {row['fetches_used']}/3 | Failures: {row['fetch_failures']}/3"
        )
        print("\n--- Chronological Event Timeline ---")
        for evt in events:
            print(f"[#{evt.seq_id}] {evt.created_at} {evt.event_type}")
            print(f"    {json.dumps(evt.payload, ensure_ascii=False)}")

        if row["answer_json"]:
            ans = (
                json.loads(row["answer_json"])
                if isinstance(row["answer_json"], str)
                else row["answer_json"]
            )
            print("\n--- Verified Answer ---")
            print(json.dumps(ans, indent=2, ensure_ascii=False))
        if row["assessment_json"]:
            assess = (
                json.loads(row["assessment_json"])
                if isinstance(row["assessment_json"], str)
                else row["assessment_json"]
            )
            print("\n--- System Assessment ---")
            print(json.dumps(assess, indent=2, ensure_ascii=False))
        return 0
    finally:
        await db.close()


def main() -> None:
    if len(sys.argv) != 2:
        print("Usage: python scripts/replay_run.py <run_id>", file=sys.stderr)
        sys.exit(2)
    sys.exit(asyncio.run(_replay(sys.argv[1])))


if __name__ == "__main__":
    main()
