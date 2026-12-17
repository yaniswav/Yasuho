"""/starboard set and /starboard threshold refuse a threshold the table rejects.

The threshold columns are INTEGER with CHECK (threshold >= 1): a 0, a negative
or a value past the INTEGER range used to reach the database and come back as
a raw CheckViolation / DataError through the generic error handler. And
/starboard threshold on a server with no starboard updated nothing but still
replied with a success embed.

Typography rule: ASCII '-' and '...' only.
"""

import types

from cogs.config.starboard import Starboard

POSITIVE = "The star threshold must be a positive whole number."
SET_FIRST = "Set up the main starboard first with `/starboard set`."


class _Pool:
    def __init__(self, row=None):
        self.row = row
        self.queries = []

    async def fetchrow(self, query, *args):
        self.queries.append((" ".join(query.split()), args))
        return self.row

    async def execute(self, query, *args):
        self.queries.append((" ".join(query.split()), args))


class _Ctx:
    interaction = None

    def __init__(self):
        self.guild = types.SimpleNamespace(id=42)
        self.author = types.SimpleNamespace(id=1)
        self.sent = []

    async def send(self, *args, **kwargs):
        self.sent.append(args[0] if args else kwargs)


def _cog(row=None):
    pool = _Pool(row)
    cog = Starboard(types.SimpleNamespace(db_pool=pool))
    return cog, pool


async def test_set_refuses_an_out_of_range_threshold_before_the_db():
    channel = types.SimpleNamespace(id=9, mention="#stars")
    for bad in (0, -3, 2**31):
        cog, pool = _cog()
        ctx = _Ctx()
        await cog.starboard_set.callback(cog, ctx, channel, bad)
        assert ctx.sent == [POSITIVE]
        assert pool.queries == []
        assert 42 not in cog._config


async def test_threshold_refuses_an_out_of_range_value_before_the_db():
    for bad in (0, -1, 2**31):
        cog, pool = _cog(row={"guild_id": 42})
        ctx = _Ctx()
        await cog.starboard_threshold.callback(cog, ctx, bad, 1)
        assert ctx.sent == [POSITIVE]
        assert pool.queries == []


async def test_threshold_without_a_starboard_says_so_instead_of_success():
    cog, pool = _cog(row=None)  # UPDATE ... RETURNING matched no row
    ctx = _Ctx()
    await cog.starboard_threshold.callback(cog, ctx, 5, 1)
    assert ctx.sent == [SET_FIRST]
    assert len(pool.queries) == 1 and "RETURNING" in pool.queries[0][0]


async def test_threshold_updates_an_existing_starboard():
    cog, pool = _cog(row={"guild_id": 42})
    cog._config[42] = (9, 3)
    ctx = _Ctx()
    await cog.starboard_threshold.callback(cog, ctx, 5, 1)
    assert pool.queries[0][1] == (42, 5)
    assert cog._config[42] == (9, 5)
    assert len(ctx.sent) == 1 and "embed" in ctx.sent[0]


async def test_extra_board_threshold_shares_the_range():
    cog, pool = _cog(row={"slot": 2})
    ctx = _Ctx()
    await cog.starboard_threshold.callback(cog, ctx, 2**31, 2)
    assert ctx.sent == [POSITIVE]
    assert pool.queries == []
