"""blacklist remove must only lift the bans the blacklist itself issued."""

import asyncio
import types

import discord

from cogs.moderation import blacklist
from cogs.system import events


def _http_error(cls, status):
    response = types.SimpleNamespace(status=status, reason="x")
    return cls(response, "x")


class _Guild:
    def __init__(self, gid, *, ban_reason=None, fetch_error=None):
        self.id = gid
        self.ban_reason = ban_reason
        self.fetch_error = fetch_error
        self.unbans = []

    async def fetch_ban(self, user):
        if self.fetch_error is not None:
            raise self.fetch_error
        return types.SimpleNamespace(user=user, reason=self.ban_reason)

    async def unban(self, user, *, reason=None):
        self.unbans.append((user.id, reason))


class _Pool:
    def __init__(self):
        self.calls = []

    async def execute(self, *args):
        self.calls.append(args)
        return "DELETE 1"


class _Context:
    def __init__(self):
        self.sent = []

    async def send(self, *args, **kwargs):
        self.sent.append((args, kwargs))


def _bot(guilds):
    return types.SimpleNamespace(
        db_pool=_Pool(),
        blacklist={20},
        eager_cache_lock=asyncio.Lock(),
        guilds=guilds,
    )


async def test_blacklist_remove_keeps_bans_issued_by_server_moderators():
    own = _Guild(1, ban_reason=blacklist.BLACKLIST_BAN_REASON)
    foreign = _Guild(2, ban_reason="Harassment")
    no_reason = _Guild(3, ban_reason=None)
    not_banned = _Guild(4, fetch_error=_http_error(discord.NotFound, 404))
    forbidden = _Guild(5, fetch_error=_http_error(discord.Forbidden, 403))
    last = _Guild(6, ban_reason=blacklist.BLACKLIST_BAN_REASON)
    bot = _bot([own, foreign, no_reason, not_banned, forbidden, last])
    user = types.SimpleNamespace(id=20)

    cog = blacklist.Blacklist(bot)
    await blacklist.Blacklist.blacklist_remove.callback(cog, _Context(), user)

    assert own.unbans == [(20, "Unblacklisted")]
    assert last.unbans == [(20, "Unblacklisted")]
    assert foreign.unbans == []
    assert no_reason.unbans == []
    assert not_banned.unbans == []
    assert forbidden.unbans == []
    assert 20 not in bot.blacklist


async def test_blacklist_add_bans_with_the_reason_remove_matches():
    class _BanGuild:
        id = 7
        chunked = True

        def __init__(self):
            self.bans = []

        def get_member(self, _user_id):
            return None

        async def ban(self, user, *, reason=None):
            self.bans.append(reason)

    guild = _BanGuild()
    bot = _bot([guild])
    bot.blacklist = set()
    cog = blacklist.Blacklist(bot)
    await blacklist.Blacklist.blacklist_add.callback(
        cog, _Context(), types.SimpleNamespace(id=20, bot=False)
    )

    assert guild.bans == [blacklist.BLACKLIST_BAN_REASON]
    # An older tempban expiry must not lift the blacklist ban.
    tempban_deletes = [c for c in bot.db_pool.calls if "tempban" in c[0]]
    assert [c[1:] for c in tempban_deletes] == [("7", "20")]


async def test_blacklist_remove_lifts_the_ban_issued_at_join_time():
    # on_member_join bans a blacklisted user who joins later with its own
    # reason; that ban is the bot's too and must be lifted like the others.
    joined_later = _Guild(1, ban_reason="Blacklisted from bot")
    foreign = _Guild(2, ban_reason="Harassment")
    bot = _bot([joined_later, foreign])
    user = types.SimpleNamespace(id=20)

    cog = blacklist.Blacklist(bot)
    await blacklist.Blacklist.blacklist_remove.callback(cog, _Context(), user)

    assert joined_later.unbans == [(20, "Unblacklisted")]
    assert foreign.unbans == []


def test_bot_ban_reasons_keep_the_strings_already_stored_on_bans():
    # Existing bans carry these exact strings: renaming either would strand them.
    assert blacklist.BLACKLIST_BAN_REASONS == {"Blacklisted", "Blacklisted from bot"}


async def test_join_ban_uses_a_reason_blacklist_remove_lifts():
    class _JoinGuild:
        id = 42
        owner_id = 1
        me = types.SimpleNamespace(
            guild_permissions=discord.Permissions(ban_members=True), top_role=10
        )

        def __init__(self):
            self.bans = []

        async def ban(self, member, *, reason=None):
            self.bans.append(reason)

    class _Member:
        id = 20
        top_role = 5

        def __init__(self, guild):
            self.guild = guild

        async def send(self, *_args, **_kwargs):
            pass

    guild = _JoinGuild()
    cog = object.__new__(events.Events)
    cog.bot = types.SimpleNamespace(db_pool=None, blacklist={20})
    await cog.on_member_join(_Member(guild))

    assert guild.bans == [blacklist.BLACKLIST_JOIN_BAN_REASON]
    assert guild.bans[0] in blacklist.BLACKLIST_BAN_REASONS
