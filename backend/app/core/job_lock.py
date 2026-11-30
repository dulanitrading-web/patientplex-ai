"""Run guards for background jobs.

Uvicorn runs several worker processes (``--workers``) and the cron HTTP
endpoints can be called while the in-process scheduler is running the same
job. Two mechanisms keep jobs single:

* ``job_lock(name)`` - a non-blocking per-job guard. On Postgres it takes a
  session advisory lock (shared by every process and instance); elsewhere an
  in-process lock. A second caller gets ``False`` and should skip.
* ``SchedulerLeadership`` - one process (across all workers/instances) holds
  a long-lived advisory lock and is the only one that runs the scheduler.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
from contextlib import asynccontextmanager
from typing import Any, Awaitable, Callable

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

logger = logging.getLogger(__name__)

_local_locks: dict[str, asyncio.Lock] = {}


def lock_key(name: str) -> int:
    """Stable signed 64-bit key for pg advisory locks."""
    return int.from_bytes(hashlib.sha256(name.encode()).digest()[:8], "big", signed=True)


def _default_engine() -> AsyncEngine:
    from app.db.session import engine

    return engine


@asynccontextmanager
async def job_lock(name: str, engine: AsyncEngine | None = None):
    """Yield True if this caller owns the job ``name``; False if it is running elsewhere."""
    local = _local_locks.setdefault(name, asyncio.Lock())
    if local.locked():
        yield False
        return
    async with local:
        engine = engine or _default_engine()
        if engine.dialect.name != "postgresql":
            yield True
            return
        key = lock_key(f"job:{name}")
        async with engine.connect() as conn:
            acquired = bool((await conn.execute(text("SELECT pg_try_advisory_lock(:k)"), {"k": key})).scalar())
            await conn.commit()  # session-level lock survives; don't sit idle in a transaction
            if not acquired:
                yield False
                return
            try:
                yield True
            finally:
                try:
                    await conn.execute(text("SELECT pg_advisory_unlock(:k)"), {"k": key})
                    await conn.commit()
                except Exception as exc:
                    # Never return a lock-holding connection to the pool.
                    try:
                        await conn.invalidate()
                    except Exception:
                        pass
                    logger.warning("Advisory unlock failed for %s: %s", name, type(exc).__name__)


async def run_exclusive(name: str, fn: Callable[[], Awaitable[Any]], engine: AsyncEngine | None = None) -> Any:
    """Run ``fn`` under ``job_lock``. Never raises: a failed run is logged and
    the scheduler loop carries on. Returns ``{"skipped": "already_running"}``
    when another process holds the job."""
    try:
        async with job_lock(name, engine) as acquired:
            if not acquired:
                logger.info("Job %s already running elsewhere; skipped", name)
                return {"skipped": "already_running"}
            return await fn()
    except Exception as exc:
        logger.error("Job %s failed: %s", name, type(exc).__name__)
        return {"error": type(exc).__name__}


class SchedulerLeadership:
    """Elect a single scheduler process using a held advisory lock."""

    KEY = lock_key("scheduler-leader")

    def __init__(self, engine: AsyncEngine | None = None):
        self._engine = engine
        self._conn: AsyncConnection | None = None

    @property
    def engine(self) -> AsyncEngine:
        return self._engine or _default_engine()

    @property
    def is_leader(self) -> bool:
        return self._conn is not None or self.engine.dialect.name != "postgresql"

    async def try_acquire(self) -> bool:
        if self.engine.dialect.name != "postgresql":
            return True  # single-process dev/test databases
        if self._conn is not None:
            return await self.still_leader()
        conn = await self.engine.connect()
        try:
            acquired = bool((await conn.execute(text("SELECT pg_try_advisory_lock(:k)"), {"k": self.KEY})).scalar())
            await conn.commit()
        except Exception:
            await conn.close()
            raise
        if acquired:
            self._conn = conn
            return True
        await conn.close()
        return False

    async def still_leader(self) -> bool:
        if self.engine.dialect.name != "postgresql":
            return True
        if self._conn is None:
            return False
        try:
            await self._conn.execute(text("SELECT 1"))
            await self._conn.commit()
            return True
        except Exception as exc:
            logger.warning("Scheduler leader connection lost: %s", type(exc).__name__)
            await self.release()
            return False

    async def release(self) -> None:
        conn, self._conn = self._conn, None
        if conn is not None:
            try:
                # Discard the DB session itself (not just return it to the pool)
                # so Postgres releases the advisory lock.
                await conn.invalidate()
                await conn.close()
            except Exception:
                pass
