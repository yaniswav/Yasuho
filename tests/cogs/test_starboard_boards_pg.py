"""Live PostgreSQL check of the multi-starboard migration (skipped without a DSN)."""

import asyncio
import os
import types
import uuid
from pathlib import Path

import discord
import pytest

PG_DSN = os.environ.get("YASUHO_TEST_PG_DSN")
pytestmark = pytest.mark.skipif(PG_DSN is None, reason="YASUHO_TEST_PG_DSN not set")
SCHEMA_PATH = Path(__file__).resolve().parents[2] / "schema.sql"

# The pre-V5c shape: PK on message_id alone, no slot column, no boards table.
OLD = """
CREATE TABLE starboard (guild_id BIGINT PRIMARY KEY, channel_id BIGINT NOT NULL,
    threshold INTEGER NOT NULL DEFAULT 3);
CREATE TABLE starboard_entries (message_id BIGINT PRIMARY KEY, guild_id BIGINT NOT NULL,
    star_message_id BIGINT, channel_id BIGINT, star_count INTEGER NOT NULL DEFAULT 0);
INSERT INTO starboard VALUES (1, 10, 3);
INSERT INTO starboard_entries VALUES (100, 1, 500, 10, 4);
"""


@pytest.fixture
async def pool():
    import asyncpg

    schema = f"sb_test_{uuid.uuid4().hex}"
    admin = await asyncpg.connect(dsn=PG_DSN)
    await admin.execute(f'CREATE SCHEMA "{schema}"')
    pool = await asyncpg.create_pool(
        dsn=PG_DSN, min_size=1, max_size=4, server_settings={"search_path": schema}
    )
    try:
        await pool.execute(OLD)
        ddl = SCHEMA_PATH.read_text(encoding="utf-8")
        await pool.execute(ddl)
        await pool.execute(ddl)  # idempotent
        yield pool
    finally:
        await pool.close()
        await admin.execute(f'DROP SCHEMA "{schema}" CASCADE')
        await admin.close()


async def test_existing_single_board_survives_as_board_one(pool):
    row = await pool.fetchrow("SELECT * FROM starboard_entries WHERE message_id = 100")
    assert (row["slot"], row["star_message_id"], row["star_count"]) == (1, 500, 4)
    assert (await pool.fetchrow("SELECT * FROM starboard"))["threshold"] == 3


async def test_a_message_can_sit_on_two_boards_but_not_twice_on_one(pool):
    import asyncpg

    await pool.execute(
        "INSERT INTO starboard_entries (message_id, guild_id, slot) VALUES (100, 1, 2)"
    )
    with pytest.raises(asyncpg.UniqueViolationError):
        await pool.execute(
            "INSERT INTO starboard_entries (message_id, guild_id, slot) VALUES (100, 1, 2)"
        )


async def test_boards_need_board_one_and_unique_emoji_and_cascade(pool):
    import asyncpg

    await pool.execute(
        "INSERT INTO starboard_boards (guild_id, slot, channel_id, emoji) VALUES (1, 2, 11, 'x')"
    )
    with pytest.raises(asyncpg.UniqueViolationError):
        await pool.execute(
            "INSERT INTO starboard_boards (guild_id, slot, channel_id, emoji) VALUES (1, 3, 12, 'x')"
        )
    with pytest.raises(asyncpg.ForeignKeyViolationError):
        await pool.execute(
            "INSERT INTO starboard_boards (guild_id, slot, channel_id, emoji) VALUES (9, 2, 12, 'y')"
        )
    with pytest.raises(asyncpg.CheckViolationError):
        await pool.execute(
            "INSERT INTO starboard_boards (guild_id, slot, channel_id, emoji) VALUES (1, 1, 12, 'z')"
        )
    await pool.execute("DELETE FROM starboard WHERE guild_id = 1")  # dashboard disable
    assert await pool.fetchval("SELECT count(*) FROM starboard_boards") == 0


async def test_a_deleted_message_leaves_every_board_of_its_server_only(pool):
    from cogs.config.starboard import STAR, Starboard

    await pool.execute("INSERT INTO starboard (guild_id, channel_id) VALUES (8, 80)")
    await pool.execute(
        "INSERT INTO starboard_entries (message_id, guild_id, slot, star_message_id) "
        "VALUES (700, 1, 1, 71), (700, 1, 2, 72), (701, 1, 1, 73), (702, 8, 1, 74)"
    )
    guild = types.SimpleNamespace(id=1, get_channel=lambda _cid: None)
    cog = Starboard(types.SimpleNamespace(db_pool=pool, get_guild=lambda _gid: guild))
    cog._config = {1: (10, 3)}

    async def left():
        rows = await pool.fetch(
            "SELECT message_id * 10 + slot AS k FROM starboard_entries WHERE message_id >= 700"
        )
        return sorted(r["k"] for r in rows)

    await cog._forget_messages(1, {700}, STAR)
    assert await left() == [7002, 7011, 7021]
    await cog._forget_messages(1, {700, 702})
    assert await left() == [7011, 7021]


@pytest.fixture
async def boards(pool, monkeypatch):
    """Server 1 with boards 10 and 11; ``star`` posts a message of a channel there."""
    from cogs.config import starboard

    monkeypatch.setattr(starboard, "CHANNEL_DELETE_WAIT", 0)

    deleted = []

    class Board:
        def __init__(self):
            self.posts, self.reads, self.readable, self.error = [], [], True, None

        def permissions_for(self, _me):
            return types.SimpleNamespace(read_message_history=self.readable)

        async def history(self, *, limit, after, before):
            self.reads.append((after.id, before.id))
            if self.error:
                raise self.error
            for post in self.posts:
                if after.id < post.id < before.id:
                    yield post

        def get_partial_message(self, post_id):
            async def delete():
                deleted.append(post_id)

            return types.SimpleNamespace(delete=delete)

    channels = {10: Board(), 11: Board()}

    async def star(message_id, channel_id, post_id, *, board=10, slot=1, recorded=True):
        embed = discord.Embed()
        link = f"https://discord.com/channels/1/{channel_id}/{message_id}"
        embed.add_field(name="Source", value=f"[Aller au message]({link})")
        channels[board].posts.append(types.SimpleNamespace(id=post_id, embeds=[embed]))
        if recorded:
            await pool.execute(
                "INSERT INTO starboard_entries "
                "(message_id, guild_id, slot, star_message_id, channel_id) "
                "VALUES ($1, 1, $2, $3, $4)",
                message_id, slot, post_id, board,
            )

    async def left():
        rows = await pool.fetch(
            "SELECT star_message_id AS p FROM starboard_entries WHERE message_id >= 600"
        )
        return sorted(row["p"] for row in rows)

    asked = []

    async def fetch_channel(channel_id):
        asked.append(channel_id)
        status = {660: 404, 670: 403}.get(channel_id)
        if status == 404:
            raise discord.NotFound(types.SimpleNamespace(status=404, reason=""), "")
        if status == 403:
            raise discord.Forbidden(types.SimpleNamespace(status=403, reason=""), "")

    guild = types.SimpleNamespace(
        id=1, me=None, get_channel=channels.get, fetch_channel=fetch_channel,
        get_channel_or_thread=lambda cid: object() if cid == 601 else None,
    )
    cog = starboard.Starboard(
        types.SimpleNamespace(db_pool=pool, get_guild=lambda _gid: guild)
    )
    cog._config = {1: (10, 3)}
    return types.SimpleNamespace(
        cog=cog, guild=guild, channels=channels, star=star, left=left, asked=asked, deleted=deleted,
        channel=lambda cid, **kw: types.SimpleNamespace(id=cid, guild=guild, **kw),
        thread=lambda tid: types.SimpleNamespace(guild_id=1, thread_id=tid),
    )


async def test_a_deleted_channel_takes_down_the_posts_of_its_messages(boards):
    await boards.star(700, 600, 900)
    await boards.star(700, 600, 901, board=11, slot=2)
    await boards.star(701, 650, 902)  # in an open thread of the channel
    await boards.star(702, 601, 903)  # in another channel
    await boards.star(703, 660, 904)  # in an archived thread, gone with the channel
    await boards.star(704, 661, 905)  # in an archived thread of another channel
    await boards.star(705, 670, 906)  # in a thread she cannot see
    await boards.star(706, 600, 903.5, recorded=False)  # not one of her posts

    # discord.py announces the channel, then each of its open threads.
    await asyncio.gather(
        boards.cog.on_guild_channel_delete(boards.channel(600, threads=[])),
        boards.cog.on_raw_thread_delete(boards.thread(650)),
    )

    assert await boards.left() == [903, 905, 906]
    assert sorted(boards.deleted) == [900, 901, 902, 904]
    assert boards.channels[10].reads == [(899, 907)]  # once, no further than needed
    assert boards.asked == [660, 661, 670]
    assert boards.cog._deleted_channels == {}

    # Every post left is older than this channel: no board is read.
    await boards.cog.on_guild_channel_delete(boards.channel(800, threads=[]))
    assert len(boards.channels[10].reads) == 1


async def test_a_deleted_thread_leaves_the_message_it_was_opened_on(boards):
    await boards.star(650, 601, 900)  # a thread has the id of the message it starts from
    await boards.star(651, 650, 901)
    await boards.star(660, 660, 902)  # the first message of a forum post

    await boards.cog.on_raw_thread_delete(boards.thread(650))
    assert await boards.left() == [900, 902]
    await boards.cog.on_raw_thread_delete(boards.thread(660))
    assert await boards.left() == [900]
    assert boards.asked == []


@pytest.mark.parametrize("error", [
    discord.HTTPException(types.SimpleNamespace(status=503, reason=""), ""),
    TimeoutError(),
])
async def test_a_board_that_cannot_be_read_does_not_stop_the_others(boards, error):
    await boards.star(700, 600, 900)
    await boards.star(701, 600, 901, board=11, slot=2)
    boards.channels[10].error = error
    await boards.cog.on_guild_channel_delete(boards.channel(600))
    assert await boards.left() == [900]
    boards.channels[10].error, boards.channels[10].readable = None, False
    await boards.cog.on_guild_channel_delete(boards.channel(600))
    assert await boards.left() == [900]


@pytest.mark.parametrize("first_round_fails", [False, True])
async def test_a_channel_deleted_during_the_clean_up_gets_its_own_round(
    boards, first_round_fails
):
    await boards.star(700, 600, 900)
    await boards.star(701, 601, 901)
    history = boards.channels[10].history

    async def slow(**kwargs):
        if not boards.channels[10].reads:
            await boards.cog.on_guild_channel_delete(boards.channel(601))
        async for post in history(**kwargs):
            yield post

    boards.channels[10].history = slow
    if first_round_fails:
        clean_up = boards.cog._forget_channels

        async def fails_once(guild, deleted):
            await clean_up(guild, deleted)
            if 600 in deleted:
                raise RuntimeError

        boards.cog._forget_channels = fails_once
    await boards.cog.on_guild_channel_delete(boards.channel(600))
    assert await boards.left() == []
    assert boards.cog._deleted_channels == {}
