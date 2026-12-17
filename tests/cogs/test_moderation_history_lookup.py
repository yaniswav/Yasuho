"""``cases`` and ``warninfo`` look up users who are no longer in the server.

Both commands used to take a ``discord.Member``, whose converter raises
MemberNotFound for anyone not in the guild, so ``?cases <id of a banned user>``
answered "Member not found" and the moderator could not see the history of
exactly the people it matters most for. The queries only need the id: the
parameter now falls back to a ``discord.User``, while a current member (and a
nickname lookup) still resolves as a Member.

The departed-user case runs discord.py's real converter pipeline on the
command's own parameter; only the bot and guild are fakes.
"""

import types

import discord
from discord.ext import commands

from cogs.moderation import moderation
from cogs.moderation.warns import Warns

GONE_ID = 123456789012345678


def _not_found():
    return discord.NotFound(types.SimpleNamespace(status=404, reason="gone"), "gone")


class _Guild:
    id = 10
    shard_id = 0
    name = "guild"
    _state = types.SimpleNamespace(
        member_cache_flags=types.SimpleNamespace(joined=False)
    )

    def get_member(self, _uid):
        return None

    def get_member_named(self, _name):
        return None

    async def fetch_member(self, _uid):
        raise _not_found()


class _Bot:
    def __init__(self, user):
        self._user = user
        self.db_pool = None

    def _get_websocket(self, shard_id=None):
        # Rate-limited gateway makes MemberConverter fall back to fetch_member,
        # which 404s: the user is not in the guild.
        return types.SimpleNamespace(is_ratelimited=lambda: True)

    def get_user(self, _uid):
        return None

    async def fetch_user(self, uid):
        assert uid == self._user.id
        return self._user


async def _convert(command, user):
    ctx = types.SimpleNamespace(
        bot=_Bot(user),
        guild=_Guild(),
        message=types.SimpleNamespace(mentions=[]),
        _state=None,
    )
    param = command.clean_params["member"]
    return await commands.run_converters(ctx, param.converter, str(user.id), param)


class _User:
    id = GONE_ID
    mention = f"<@{GONE_ID}>"

    def __str__(self):
        return "gone"


def _departed_user():
    return _User()


async def test_cases_resolves_the_id_of_a_user_who_left():
    user = _departed_user()
    resolved = await _convert(moderation.Moderation.cases, user)
    assert resolved is user


async def test_warninfo_resolves_the_id_of_a_user_who_left():
    user = _departed_user()
    resolved = await _convert(Warns.warninfo, user)
    assert resolved is user


class _Ctx:
    def __init__(self):
        self.guild = _Guild()
        self.author = types.SimpleNamespace(id=1)
        self.sent = []

    async def send(self, *args, **kwargs):
        self.sent.append((args, kwargs))


async def test_cases_queries_the_departed_users_history(fake_pool):
    cog = moderation.Moderation(types.SimpleNamespace(db_pool=fake_pool))
    ctx = _Ctx()

    await moderation.Moderation.cases.callback(cog, ctx, _departed_user())

    method, _query, args = fake_pool.calls[-1]
    assert method == "fetch"
    assert args[:2] == (10, GONE_ID)


async def test_warninfo_reports_the_departed_users_warns(fake_pool):
    fake_pool.fetchval_return = 2
    cog = Warns(types.SimpleNamespace(db_pool=fake_pool))
    ctx = _Ctx()

    await Warns.warninfo.callback(cog, ctx, _departed_user())

    assert fake_pool.calls[-1][2] == (10, GONE_ID)
    assert f"<@{GONE_ID}> has 2 warn(s)" in ctx.sent[-1][0][0]
