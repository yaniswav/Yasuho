"""Live PostgreSQL checks of the music start counters (skipped without a DSN)."""

import datetime
import os
import types
import uuid
from pathlib import Path

import pytest

from cogs.system import botstats
from tools import music_usage

PG_DSN = os.environ.get("YASUHO_TEST_PG_DSN")
pytestmark = pytest.mark.skipif(PG_DSN is None, reason="YASUHO_TEST_PG_DSN not set")
SCHEMA_PATH = Path(__file__).resolve().parents[2] / "schema.sql"
DAY = datetime.date(2026, 12, 23)


def _ago(days):
    return DAY - datetime.timedelta(days=days)


@pytest.fixture
async def pool():
    import asyncpg

    schema = f"music_usage_test_{uuid.uuid4().hex}"
    admin = await asyncpg.connect(dsn=PG_DSN)
    await admin.execute(f'CREATE SCHEMA "{schema}"')
    pool = await asyncpg.create_pool(
        dsn=PG_DSN, min_size=1, max_size=2, server_settings={"search_path": schema}
    )
    try:
        ddl = SCHEMA_PATH.read_text(encoding="utf-8")
        await pool.execute(ddl)
        await pool.execute(ddl)  # idempotent
        yield pool
    finally:
        await pool.close()
        await admin.execute(f'DROP SCHEMA "{schema}" CASCADE')
        await admin.close()


async def test_flush_adds_the_windows_sum_and_the_prune_cuts(pool):
    cog = botstats.BotStats(types.SimpleNamespace(db_pool=pool))
    for days, outcome, count in (
        (0, "asked", 2),
        (6, "asked", 3),
        (7, "asked", 5),
        (29, "heard", 7),
        (30, "asked", 11),
        (400, "asked", 13),
        (401, "asked", 17),
    ):
        cog.music[_ago(days), outcome] += count
    await cog.flush_usage(today=DAY)
    cog.music[DAY, "asked"] += 1
    cog.music[DAY, "not_found"] += 1
    await cog.flush_usage(today=DAY)

    rows = await pool.fetch("SELECT day, outcome, count FROM music_usage")
    assert {(DAY - r["day"]).days: r["count"] for r in rows if r["outcome"] == "asked"} == {
        0: 3,
        6: 3,
        7: 5,
        30: 11,
        400: 13,
    }
    week, month = await music_usage.fetch_music_usage(pool, timeout=5, today=DAY)
    assert week == (7, {"asked": 6, "heard": 0, "not_found": 1})
    assert month == (30, {"asked": 11, "heard": 7, "not_found": 1})


@pytest.mark.parametrize("outcome, count", [("other", 1), ("asked", -1)])
async def test_the_table_refuses_what_it_does_not_know(pool, outcome, count):
    import asyncpg

    with pytest.raises(asyncpg.CheckViolationError):
        await pool.execute(music_usage.FLUSH, [DAY], [outcome], [count])


async def test_every_outcome_the_code_counts_fits_the_table(pool):
    n = len(music_usage.OUTCOMES)
    await pool.execute(
        music_usage.FLUSH, [DAY] * n, list(music_usage.OUTCOMES), [1] * n
    )
    assert await pool.fetchval("SELECT count(*) FROM music_usage") == n
