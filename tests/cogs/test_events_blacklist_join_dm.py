"""A blacklisted user who joins is DMed before the join ban, not after.

The DM used to go out after ``guild.ban``, when the user usually shares no
guild with the bot any more, so Discord refused it and the user never learned
why. The DM now goes first (best effort, never blocking the ban) and is
deleted again if the ban fails, so it does not claim a ban that did not happen.

Pure fakes only - no Discord, DB or network.
"""

import types

import discord

from cogs.moderation.blacklist import BLACKLIST_JOIN_BAN_REASON
from cogs.system import events


def _http_error(cls, status, reason):
    return cls(types.SimpleNamespace(status=status, reason=reason), reason)


class _Dm:
    def __init__(self, log):
        self.log = log

    async def delete(self):
        self.log.append("dm_delete")


class _Guild:
    id = 42
    owner_id = 1

    def __init__(self, log, ban_error=None, can_ban=True, bot_top=10):
        self.log = log
        self.ban_error = ban_error
        self.ban_reasons = []
        self.me = types.SimpleNamespace(
            guild_permissions=discord.Permissions(ban_members=can_ban),
            top_role=bot_top,
        )

    async def ban(self, member, *, reason=None):
        self.log.append("ban")
        self.ban_reasons.append(reason)
        if self.ban_error is not None:
            raise self.ban_error


class _Member:
    id = 20

    top_role = 5

    def __init__(self, guild, log, dm_error=None):
        self.guild = guild
        self.log = log
        self.dm_error = dm_error

    async def send(self, *_args, **_kwargs):
        self.log.append("dm")
        if self.dm_error is not None:
            raise self.dm_error
        return _Dm(self.log)


async def _join(*, ban_error=None, dm_error=None, **guild_kwargs):
    log = []
    guild = _Guild(log, ban_error=ban_error, **guild_kwargs)
    cog = object.__new__(events.Events)
    cog.bot = types.SimpleNamespace(db_pool=None, blacklist={20})
    await cog.on_member_join(_Member(guild, log, dm_error=dm_error))
    return log, guild


async def test_dm_is_sent_before_the_ban():
    log, guild = await _join()

    assert log == ["dm", "ban"]
    assert guild.ban_reasons == [BLACKLIST_JOIN_BAN_REASON]


async def test_dm_is_deleted_when_the_ban_is_forbidden():
    log, _guild = await _join(
        ban_error=_http_error(discord.Forbidden, 403, "Missing Permissions")
    )

    assert log == ["dm", "ban", "dm_delete"]


async def test_ban_is_still_attempted_when_dms_are_closed():
    log, guild = await _join(
        dm_error=_http_error(discord.Forbidden, 403, "Cannot send messages")
    )

    assert log == ["dm", "ban"]
    assert guild.ban_reasons == [BLACKLIST_JOIN_BAN_REASON]


async def test_failed_ban_after_a_refused_dm_has_nothing_to_delete():
    log, _guild = await _join(
        dm_error=_http_error(discord.Forbidden, 403, "Cannot send messages"),
        ban_error=_http_error(discord.HTTPException, 500, "Server Error"),
    )

    assert log == ["dm", "ban"]


async def test_no_dm_when_the_bot_cannot_ban():
    log, guild = await _join(can_ban=False)

    # No notice for a ban that cannot happen; the ban is still tried.
    assert log == ["ban"]
    assert guild.ban_reasons == [BLACKLIST_JOIN_BAN_REASON]


async def test_no_dm_when_the_member_outranks_the_bot():
    log, _guild = await _join(bot_top=3)

    assert log == ["ban"]
