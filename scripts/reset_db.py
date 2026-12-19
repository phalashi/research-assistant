from __future__ import annotations

import asyncio

from app.core.config import Settings
from app.db.pool import DatabasePool


async def _main() -> None:
    settings = Settings()
    db = DatabasePool(settings.DATABASE_URL)
    await db.connect()
    try:
        applied = await db.apply_migrations()
        await db.reset_database()
        print("PostgreSQL database reset complete.")
        print(f"Applied migrations: {applied or ['(already up to date)']}")
    finally:
        await db.close()


if __name__ == "__main__":
    asyncio.run(_main())
