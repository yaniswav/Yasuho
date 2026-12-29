"""Yasuho+ rows against a live PostgreSQL (skipped without a DSN)."""

import datetime
import os
import types
import uuid
from pathlib import Path

import discord
import pytest

from cogs.system import events
from tools import premium, retention

PG_DSN = os.environ.get("YASUHO_TEST_PG_DSN")
pytestmark = pytest.mark.skipif(PG_DSN is None, reason="YASUHO_TEST_PG_DSN not set")
SCHEMA_PATH = Path(__file__).resolve().parents[2] / "schema.sql"
DAY = datetime.timedelta(days=1)


@pytest.fixture
async def pool():
    import asyncpg

    schema = f"prem_test_{uuid.uuid4().hex}"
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


async def _grant(pool, guild_id, **kwargs):
    return await premium.create_grant(
        pool, product="yasuho_plus", scope_type="guild", granted_by=1,
        guild_id=guild_id, **kwargs,
    )


async def test_a_gift_waiting_for_the_bot_is_not_leftover_data(pool):
    now = discord.utils.utcnow()
    await _grant(pool, 1)
    await _grant(pool, 2, expires_at=now + DAY)
    await _grant(pool, 3, expires_at=now - DAY)
    revoked = await _grant(pool, 4)
    await pool.execute("UPDATE premium_grants SET revoked_at = now() WHERE id = $1", revoked)
    await _grant(pool, 5)
    await pool.execute("INSERT INTO prefixes (guild_id, prefix) VALUES (5, '!')")

    # Given again after a first gift that ended.
    await _grant(pool, 6, expires_at=now - DAY)
    await _grant(pool, 6)

    rows = await pool.fetch(retention.STORED_GUILD_IDS_QUERY)
    assert {row["guild_id"] for row in rows} == {3, 4, 5}


async def test_a_gift_made_after_the_server_left_outlives_its_purge(pool):
    now = discord.utils.utcnow()
    left = now - 31 * DAY

    async def gift(guild_id, granted_at, **kwargs):
        grant = await _grant(pool, guild_id, **kwargs)
        await pool.execute(
            "UPDATE premium_grants SET granted_at = $2 WHERE id = $1", grant, granted_at
        )
        return grant

    await gift(1, left - DAY)  # before it left
    await gift(1, left + DAY, expires_at=now - DAY)  # ended since
    revoked = await gift(1, left + DAY)
    await pool.execute("UPDATE premium_grants SET revoked_at = now() WHERE id = $1", revoked)
    kept = {await gift(1, left + DAY), await gift(1, left + DAY, expires_at=now + DAY)}
    other = await gift(2, left - DAY)
    await pool.execute("INSERT INTO prefixes (guild_id, prefix) VALUES (1, '!')")
    await retention.schedule_guild_purge(pool, 1, left_at=left)
    assert (await retention.claim_due_guild(pool))["guild_id"] == 1

    counts = await retention.purge_claimed_guild(pool, 1)

    assert (counts["premium_grants"], counts["prefixes"]) == (3, 1)
    rows = await pool.fetch("SELECT id FROM premium_grants")
    assert {row["id"] for row in rows} == kept | {other}
    # Nothing left to purge, and the reminder the purge keeps plans no other one.
    await pool.execute(
        "INSERT INTO timers (event, expires, extra) VALUES ('reminder', $1, $2)",
        now + DAY, '{"guild_id": 1}',
    )
    assert await retention.reconcile_guild_jobs(pool, [2]) == 0


@pytest.mark.parametrize("found_by", ["discord", "the daily pass"])
async def test_a_gift_survives_a_purge_whose_departure_nobody_saw(pool, found_by):
    # The server left long ago. Discord names it again, or the daily pass finds
    # leftover data, after the gift was made.
    await _grant(pool, 1)
    await pool.execute("INSERT INTO prefixes (guild_id, prefix) VALUES (1, '!')")
    if found_by == "discord":
        await retention.schedule_guild_purge(pool, 1, keep_existing=True)
    else:
        assert await retention.reconcile_guild_jobs(pool, [2]) == 1
    left = await pool.fetchval("SELECT purge_after - now() FROM guild_retention_jobs")
    assert 29 * DAY < left <= 30 * DAY
    await pool.execute("UPDATE guild_retention_jobs SET purge_after = now()")
    await retention.claim_due_guild(pool)

    counts = await retention.purge_claimed_guild(pool, 1)

    assert (counts["premium_grants"], counts["prefixes"]) == (0, 1)


async def test_a_server_that_comes_back_has_its_yasuho_plus_at_once(pool, monkeypatch):
    monkeypatch.setattr(premium, "YASUHO_PLUS_SKU", 111)
    await _grant(pool, 1)
    bot = types.SimpleNamespace(
        db_pool=pool, premium=premium.EntitlementCache(), get_cog=lambda _name: None,
        prefixes={}, autoroles={}, muteroles={},
    )
    await premium.upsert_entitlement(pool, types.SimpleNamespace(
        id=9, sku_id=111, guild_id=2, user_id=None, type=8, deleted=False,
        consumed=False, starts_at=discord.utils.utcnow(), ends_at=None,
    ))
    cog = object.__new__(events.Events)
    cog.bot = bot

    async def nothing(*_args):
        return None

    monkeypatch.setattr(events.botstats_growth, "record_guild_event", nothing)
    for guild_id in (1, 2, 3):
        await cog.on_guild_join(types.SimpleNamespace(id=guild_id))
        assert bot.premium.is_guild_premium(guild_id) is (guild_id != 3)


def _remote(ends_at):
    return types.SimpleNamespace(
        id=9, sku_id=111, guild_id=2, user_id=None, type=8, deleted=False,
        consumed=False, starts_at=None, ends_at=ends_at, application_id=7,
    )


async def _ended(pool, listing):
    return (await premium.reconcile(pool, listing, application_id=7))["ended_rows"]


async def test_a_missed_end_is_found_from_the_stored_row(pool):
    async def listing(*items):
        for item in items:
            yield item

    await premium.upsert_entitlement(pool, _remote(None))
    over = _remote(discord.utils.utcnow() - DAY)
    assert len(await _ended(pool, listing(over))) == 1
    assert await _ended(pool, listing(over)) == []
    assert await _ended(pool, listing()) == []


async def test_an_end_announced_by_an_event_during_the_pass_is_not_found_again(pool):
    """The page was fetched before the event: its empty end date must neither
    announce anything nor erase the date the event wrote."""
    end = discord.utils.utcnow() - DAY
    await premium.upsert_entitlement(pool, _remote(None))

    async def listing(page):
        await premium.upsert_entitlement_event(pool, _remote(end))
        yield _remote(page)

    for page in (None, end):
        assert await _ended(pool, listing(page)) == []
        assert (await premium.load_entitlement_state(pool, 9))["ends_at"] == end


async def test_a_subscription_taken_up_again_during_the_pass_is_not_an_end(pool):
    """The page still had the end date the member has just cancelled."""
    await premium.upsert_entitlement(pool, _remote(None))

    async def listing():
        await premium.upsert_entitlement_event(pool, _remote(None))
        yield _remote(discord.utils.utcnow() + DAY)

    assert await _ended(pool, listing()) == []
    assert (await premium.load_entitlement_state(pool, 9))["ends_at"] is None


async def test_a_refund_between_the_read_and_the_write_is_told_once(pool, monkeypatch):
    await premium.upsert_entitlement(pool, _remote(None))
    load = premium.load_entitlement_state

    async def read_then_refund(*args):
        state = await load(*args)
        await premium.upsert_entitlement_event(pool, _remote(None), force_deleted=True)
        return state

    async def listing():
        yield _remote(None)

    monkeypatch.setattr(premium, "load_entitlement_state", read_then_refund)
    assert await _ended(pool, listing()) == []  # on_entitlement_delete tells it
    assert (await load(pool, 9))["deleted"] is True


async def test_a_purchase_gone_from_the_listing_keeps_its_start_date(pool):
    """A missing start date labels it a test purchase in the owner's message."""
    bought = _remote(None)
    bought.starts_at = discord.utils.utcnow() - DAY

    async def nothing():
        return
        yield

    await premium.upsert_entitlement(pool, bought)
    (row,) = await _ended(pool, nothing())
    assert row["starts_at"] == bought.starts_at


async def test_a_purchase_made_during_the_pass_is_not_taken_back(pool):
    async def listing():
        await premium.upsert_entitlement_event(pool, _remote(None))
        return
        yield

    assert await _ended(pool, listing()) == []
    assert (await premium.load_entitlement_state(pool, 9))["deleted"] is False
    assert len(await _ended(pool, listing_of_nothing())) == 1  # still gone at the next pass


async def listing_of_nothing():
    return
    yield
