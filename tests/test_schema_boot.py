"""``core.Yasuho._apply_schema``: schema.sql must not wait forever on a lock.

The script ALTERs tables at every boot. Without a lock_timeout, a session
holding a conflicting lock parks the boot while the queued ACCESS EXCLUSIVE
request stalls every other query on that table. The timeout must ride in the
SAME execute (so SET LOCAL covers the implicit transaction and nothing else),
and a timeout must be logged and re-raised, never swallowed.
"""

from __future__ import annotations

import logging

import asyncpg
import pytest

import core


class _RecordingPool:
    def __init__(self, error=None):
        self.executed = []
        self._error = error

    async def execute(self, query, *args):
        self.executed.append(query)
        if self._error is not None:
            raise self._error
        return "SELECT 0"


async def test_the_lock_timeout_is_the_first_statement_of_the_same_script():
    pool = _RecordingPool()
    bot = core.Yasuho(db_pool=pool)

    await bot._apply_schema("CREATE TABLE IF NOT EXISTS t (x int);")

    assert len(pool.executed) == 1
    script = pool.executed[0]
    first, rest = script.split("\n", 1)
    assert first == f"SET LOCAL lock_timeout = '{core.SCHEMA_LOCK_TIMEOUT}';"
    assert rest == "CREATE TABLE IF NOT EXISTS t (x int);"


async def test_a_lock_timeout_is_logged_and_aborts_startup(caplog):
    error = asyncpg.exceptions.LockNotAvailableError(
        "canceling statement due to lock timeout"
    )
    bot = core.Yasuho(db_pool=_RecordingPool(error=error))

    with caplog.at_level(logging.ERROR, logger=core.log.name):
        with pytest.raises(asyncpg.exceptions.LockNotAvailableError):
            await bot._apply_schema("ALTER TABLE t ADD COLUMN IF NOT EXISTS y int;")

    assert any(
        record.levelno == logging.ERROR
        and "conflicting lock" in record.getMessage()
        for record in caplog.records
    )
