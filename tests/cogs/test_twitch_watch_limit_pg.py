"""Live PostgreSQL check of the Twitch watchlist limit (skipped without a DSN)."""

import os
import types
import uuid
from pathlib import Path

import pytest

from cogs.config import twitch

PG_DSN = os.environ.get("YASUHO_TEST_PG_DSN")
pytestmark = pytest.mark.skipif(PG_DSN is None, reason="YASUHO_TEST_PG_DSN not set")
SCHEMA_PATH = Path(__file__).resolve().parents[2] / "schema.sql"


@pytest.fixture
async def pool():
    import asyncpg

    schema = f"tw_test_{uuid.uuid4().hex}"
    admin = await asyncpg.connect(dsn=PG_DSN)
    await admin.execute(f'CREATE SCHEMA "{schema}"')
    pool = await asyncpg.create_pool(
        dsn=PG_DSN, min_size=1, max_size=2, server_settings={"search_path": schema}
    )
    try:
        await pool.execute(SCHEMA_PATH.read_text(encoding="utf-8"))
        yield pool
    finally:
        await pool.close()
        await admin.execute(f'DROP SCHEMA "{schema}" CASCADE')
        await admin.close()


async def test_a_full_list_takes_nobody_new_but_keeps_everybody(pool, monkeypatch):
    async def get_config(_guild_id):
        return {}

    async def nothing(*_args):
        return None

    async def watch(member_id, channel_id=None, guild_id=1):
        said = []

        async def send(text=None, **_kwargs):
            said.append(text)

        channel = channel_id and types.SimpleNamespace(id=channel_id, mention="c")
        await twitch.Twitch.twitch_watch.callback(
            types.SimpleNamespace(
                bot=types.SimpleNamespace(db_pool=pool), get_config=get_config
            ),
            types.SimpleNamespace(
                guild=types.SimpleNamespace(id=guild_id), author=None, send=send
            ),
            types.SimpleNamespace(id=member_id, mention="m"),
            channel,
        )
        return said[0]  # None: the card that says it is done

    for name in ("refusal", "stored_refusal"):
        monkeypatch.setattr(twitch.channel_access, name, lambda *_a, **_k: None)
    monkeypatch.setattr(twitch, "load_presences", nothing)
    assert await watch(1) is None  # an empty list
    await pool.execute(
        "INSERT INTO twitch_alert SELECT 1, n, 0, NULL FROM generate_series(2, $1) n",
        twitch.MAX_WATCHED - 1,
    )
    assert await watch(500) is None  # the last place
    assert str(twitch.MAX_WATCHED) in await watch(501)
    assert await watch(500, 7) is None  # moved to another channel
    assert await watch(501, guild_id=2) is None  # another server
    await pool.execute(  # above the limit already, from before it existed
        "INSERT INTO twitch_alert SELECT 1, n, 0, NULL FROM generate_series(600, 650) n"
    )
    assert "maximum" in await watch(501)
    assert await watch(600, 7) is None
    rows = await pool.fetch("SELECT user_id, channel_id FROM twitch_alert WHERE guild_id = 1")
    assert len(rows) == twitch.MAX_WATCHED + 51
    assert {(500, 7), (600, 7)} <= {tuple(row) for row in rows}
