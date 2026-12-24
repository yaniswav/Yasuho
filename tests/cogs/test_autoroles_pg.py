"""Live PostgreSQL checks of the auto-role store (skipped without a DSN)."""

import asyncio
import json
import os
import uuid
from pathlib import Path

import pytest

from tools import autoroles

PG_DSN = os.environ.get("YASUHO_TEST_PG_DSN")
pytestmark = pytest.mark.skipif(PG_DSN is None, reason="YASUHO_TEST_PG_DSN not set")
SCHEMA_PATH = Path(__file__).resolve().parents[2] / "schema.sql"
GID = 77


@pytest.fixture
async def pool():
    import asyncpg

    schema = f"ar_test_{uuid.uuid4().hex}"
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


async def _stored(pool):
    first = await pool.fetchval("SELECT role_id FROM autorole WHERE guild_id = $1", GID)
    blob = await pool.fetchval(
        "SELECT settings FROM guild_settings WHERE guild_id = $1", GID
    )
    return first, json.loads(blob) if blob else None


async def test_the_first_role_and_the_others_are_kept_apart(pool):
    await pool.execute(
        "INSERT INTO guild_settings (guild_id, settings) VALUES ($1, $2::jsonb)",
        GID,
        '{"autorole_skip_bots": true}',
    )
    assert await autoroles.load_one(pool, GID) is None
    assert await autoroles.update(pool, GID, lambda _: [5]) == ((), (5,))
    assert await autoroles.update(pool, GID, lambda c: [*c, 6, 7]) == ((5,), (5, 6, 7))
    skip = {"autorole_skip_bots": True}
    assert await _stored(pool) == (5, {**skip, "autorole_more": ["6", "7"]})
    assert await autoroles.load_one(pool, GID) == (5, 6, 7)
    assert await autoroles.load_all(pool) == {GID: (5, 6, 7)}

    # The next one takes the first place.
    await autoroles.update(pool, GID, lambda c: [r for r in c if r != 5])
    assert await _stored(pool) == (6, {**skip, "autorole_more": ["7"]})
    await autoroles.update(pool, GID, lambda _: [])
    assert await _stored(pool) == (None, {**skip, "autorole_more": []})
    assert await autoroles.load_all(pool) == {}


async def test_a_server_from_before_the_list_keeps_its_role(pool):
    await pool.execute("INSERT INTO autorole VALUES ($1, 5)", GID)
    assert await autoroles.load_all(pool) == {GID: (5,)}
    assert await autoroles.update(pool, GID, lambda c: [*c, 6]) == ((5,), (5, 6))
    assert await _stored(pool) == (5, {"autorole_more": ["6"]})


async def test_a_list_left_without_a_first_role_is_off_and_not_revived(pool):
    await pool.execute(
        "INSERT INTO guild_settings (guild_id, settings) VALUES ($1, $2::jsonb)",
        GID,
        '{"autorole_more": ["8", "9"]}',
    )
    assert await autoroles.load_one(pool, GID) is None
    assert await autoroles.update(pool, GID, lambda c: [*c, 5]) == ((), (5,))
    assert await _stored(pool) == (5, {"autorole_more": []})


async def test_removing_all_also_clears_a_list_left_behind(pool):
    await pool.execute(
        "INSERT INTO guild_settings (guild_id, settings) VALUES ($1, $2::jsonb)",
        GID,
        '{"autorole_more": ["8"]}',
    )
    assert await autoroles.update(pool, GID, lambda _: []) == ((), ())
    assert await _stored(pool) == (None, {"autorole_more": []})


async def test_two_additions_at_once_are_both_kept(pool):
    async def add(role_id):
        await autoroles.update(pool, GID, lambda c: [*c, role_id])

    await asyncio.wait_for(asyncio.gather(*(add(r) for r in range(1, 9))), 20)
    assert sorted(await autoroles.load_one(pool, GID)) == list(range(1, 9))


async def test_a_save_from_the_dashboard_at_the_same_moment_does_not_deadlock(pool):
    """The dashboard locks guild_settings, then autorole. So must the bot."""
    await autoroles.update(pool, GID, lambda _: [5])
    async with pool.acquire() as site, site.transaction():
        await site.execute(
            "UPDATE guild_settings SET settings = "
            """'{"autorole_more": ["6"]}' WHERE guild_id = $1""",
            GID,
        )
        add = asyncio.create_task(autoroles.update(pool, GID, lambda c: [*c, 7]))
        await asyncio.sleep(0.3)
        assert not add.done()
        await site.execute("SET LOCAL lock_timeout = '3s'")
        await site.execute("UPDATE autorole SET role_id = 4 WHERE guild_id = $1", GID)
    assert await asyncio.wait_for(add, 10) == ((4, 6), (4, 6, 7))


async def test_a_failed_change_stores_nothing(pool):
    await autoroles.update(pool, GID, lambda _: [5, 6])

    def broken(_current):
        raise ValueError

    with pytest.raises(ValueError):
        await autoroles.update(pool, GID, broken)
    assert await autoroles.load_one(pool, GID) == (5, 6)
