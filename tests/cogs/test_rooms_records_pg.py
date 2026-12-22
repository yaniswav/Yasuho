"""Live PostgreSQL checks of the spawned-room records (skipped without a DSN)."""

import os
import uuid
from pathlib import Path

import pytest

from tools import retention, roomrecords

PG_DSN = os.environ.get("YASUHO_TEST_PG_DSN")
pytestmark = pytest.mark.skipif(PG_DSN is None, reason="YASUHO_TEST_PG_DSN not set")
SCHEMA_PATH = Path(__file__).resolve().parents[2] / "schema.sql"


@pytest.fixture
async def pool():
    import asyncpg

    schema = f"rr_test_{uuid.uuid4().hex}"
    admin = await asyncpg.connect(dsn=PG_DSN)
    await admin.execute(f'CREATE SCHEMA "{schema}"')
    pool = await asyncpg.create_pool(
        dsn=PG_DSN, min_size=1, max_size=4, server_settings={"search_path": schema}
    )
    try:
        await pool.execute(SCHEMA_PATH.read_text(encoding="utf-8"))
        yield pool
    finally:
        await pool.close()
        await admin.execute(f'DROP SCHEMA "{schema}" CASCADE')
        await admin.close()


async def test_rooms_are_recorded_listed_and_forgotten(pool):
    await roomrecords.record(pool, 1, "aaaa", 10)
    await roomrecords.record(pool, 1, "aaaa", 11)
    await roomrecords.record(pool, 1, "aaaa", 11)  # a repeat is a no-op
    await roomrecords.record(pool, 1, "bbbb", 12)
    await roomrecords.record(pool, 2, "aaaa", 13)  # the same hub id elsewhere
    assert [tuple(row) for row in await roomrecords.load_all(pool)] == [
        (10, 1, "aaaa"), (11, 1, "aaaa"), (12, 1, "bbbb"), (13, 2, "aaaa"),
    ]
    assert await roomrecords.load_hub(pool, 1, "aaaa") == [10, 11]
    await roomrecords.forget(pool, 10)
    assert await roomrecords.load_hub(pool, 1, "aaaa") == [11]
    await roomrecords.forget_hub(pool, 1, "aaaa")
    assert [row["channel_id"] for row in await roomrecords.load_all(pool)] == [12, 13]


async def test_the_guild_purge_and_discovery_reach_the_rows(pool):
    await roomrecords.record(pool, 1, "aaaa", 10)
    await roomrecords.record(pool, 2, "aaaa", 11)
    stored = {row["guild_id"] for row in await pool.fetch(retention.STORED_GUILD_IDS_QUERY)}
    assert {1, 2} <= stored
    await pool.execute(dict(retention.GUILD_DELETE_QUERIES)["autoroom_rooms"], 1)
    assert [row["channel_id"] for row in await roomrecords.load_all(pool)] == [11]
