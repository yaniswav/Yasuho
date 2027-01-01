"""What Discord would refuse is not asked: every refusal counts for the whole bot."""

import logging
import types
from unittest.mock import AsyncMock

import discord
import pytest
from discord.ext import commands

import core

from cogs.config import buttonroles, reactionroles, rolemenus, twitch, verification
from cogs.music import search, urlguard
from cogs.system import errors
from tools import context, modchecks
from tools.quotas import Refusals


class _Role:
    id, name, mention, managed = 5, "r", "<@&5>", False
    permissions = discord.Permissions.none()

    def __init__(self, position=1):
        self.position = position

    def is_default(self):
        return False

    def __lt__(self, other):
        return self.position < other.position

    def __ge__(self, other):
        return self.position >= other.position


def _guild(*, may=True, position=1):
    role = _Role(position)
    me = types.SimpleNamespace(
        top_role=_Role(9), guild_permissions=discord.Permissions(manage_roles=may)
    )
    return types.SimpleNamespace(id=1, me=me, roles=[role], get_role=lambda _rid: role), role


def _ctx(*, writes, slash=False, guild=True, author=7):
    allowed = discord.Permissions(send_messages=writes)
    ctx = object.__new__(context.Context)
    ctx.interaction = object() if slash else None
    ctx.command = None
    ctx.message = types.SimpleNamespace(
        guild=types.SimpleNamespace(id=1, me=None) if guild else None,
        channel=types.SimpleNamespace(permissions_for=lambda _me: allowed),
        author=types.SimpleNamespace(id=author),
    )
    return ctx


@pytest.mark.parametrize("more, asked", [
    ({"writes": False}, False),
    ({"writes": True}, True),
    ({"writes": False, "slash": True}, True),
    ({"writes": False, "guild": False}, True),
])
async def test_an_answer_that_cannot_be_written_is_not_sent(monkeypatch, more, asked):
    sent = AsyncMock()
    monkeypatch.setattr(commands.Context, "send", sent)
    ctx = _ctx(**more)
    if asked:
        await ctx.send("hi")
    else:
        # What the commands already expect from Discord.
        with pytest.raises(discord.Forbidden):
            await ctx.send("hi")
    assert sent.await_count == asked


def _handler():
    bot = types.SimpleNamespace(refusals=Refusals())
    cog = next(
        each for each in vars(errors).values()
        if isinstance(each, type) and issubclass(each, commands.Cog)
    )
    handler = object.__new__(cog)
    handler.bot = bot
    return handler, bot


async def test_that_error_is_answered_by_nothing(monkeypatch):
    sent = AsyncMock()
    monkeypatch.setattr(commands.Context, "send", sent)
    handler, bot = _handler()
    error = commands.CommandInvokeError(context.CannotAnswer())
    await handler._on_command_error(_ctx(writes=False), error)
    assert sent.await_count == 0 and not bot.refusals._members.tracked_keys()
    assert await errors._safe_send(_ctx(writes=False), "x", surface="s") is None


async def test_a_member_whose_commands_discord_refuses_gets_a_rest(monkeypatch):
    sent = AsyncMock()
    monkeypatch.setattr(commands.Context, "send", sent)
    handler, bot = _handler()
    refused = discord.Forbidden(types.SimpleNamespace(status=403, reason="x"), "no")
    asks = core.Yasuho._refused_too_often
    for _again in range(5):
        assert not asks(bot, _ctx(writes=True))
        await handler._on_command_error(_ctx(writes=True), commands.CommandInvokeError(refused))
        # An answer that is refused counts as well.
        sent.side_effect = refused
        ctx = _ctx(writes=True)
        ctx.bot, ctx.interaction = bot, None
        ctx.message.channel.send = sent
        await errors._safe_send(ctx, "x", surface="s")
        sent.side_effect = None
    assert asks(bot, _ctx(writes=True))
    # Nobody else, and nothing but text commands, is concerned.
    assert not asks(bot, _ctx(writes=True, author=8))
    assert not asks(bot, _ctx(writes=True, slash=True))
    assert not asks(bot, _ctx(writes=True, guild=False))
    for member in range(100, 110):
        for _again in range(10):
            bot.refusals.hit(1, member)
    assert asks(bot, _ctx(writes=True, author=8))


async def test_typing_asks_nothing_where_the_bot_may_not_write(monkeypatch):
    monkeypatch.setattr(commands.Context, "typing", None)
    async with _ctx(writes=False).typing():
        pass


@pytest.mark.parametrize("may, rank, owner, can", [
    (True, 1, 0, True), (False, 1, 0, False), (True, 9, 0, False), (True, 1, 7, False),
])
def test_who_can_be_punished(may, rank, owner, can):
    guild = types.SimpleNamespace(owner_id=owner, me=types.SimpleNamespace(
        top_role=_Role(9), guild_permissions=discord.Permissions(kick_members=may)
    ))
    member = types.SimpleNamespace(id=7, top_role=_Role(rank))
    assert modchecks.bot_can_punish(guild, member, "kick_members") is can


@pytest.mark.parametrize("more, can", [({}, True), ({"may": False}, False), ({"position": 9}, False)])
async def test_a_role_that_cannot_be_given_is_not_tried(
    monkeypatch, make_interaction, more, can
):
    guild, role = _guild(**more)
    assert modchecks.bot_can_assign_role(role, guild) is can
    calls = []

    class Member:
        id, bot = 7, False
        roles = ()

        async def add_roles(self, *_a, **_k):
            calls.append("add")

        async def remove_roles(self, *_a, **_k):
            calls.append("remove")

    member = Member()
    member.guild = guild
    guild.get_member = lambda _uid: member
    monkeypatch.setattr(discord, "Member", Member)

    # A reaction, added then taken back.
    emoji = discord.PartialEmoji(name="x")
    cog = types.SimpleNamespace(
        bot=types.SimpleNamespace(get_guild=lambda _gid: guild),
        cache={(3, reactionroles.emoji_key(emoji)): 5},
    )
    payload = types.SimpleNamespace(
        guild_id=1, member=member, message_id=3, emoji=emoji, user_id=7
    )
    await reactionroles.ReactionRoles.on_raw_reaction_add(cog, payload)
    await reactionroles.ReactionRoles.on_raw_reaction_remove(cog, payload)
    assert calls == ["add", "remove"] * can
    calls.clear()

    # The Live role, both ways.
    live = types.SimpleNamespace(_resolve_role=lambda *_a: role)
    await twitch.Twitch._assign_role(live, member, {})
    member.roles = (role,)
    await twitch.Twitch._remove_role(live, member, {})
    member.roles = ()
    assert calls == ["add", "remove"] * can
    calls.clear()

    # A role button.
    interaction = make_interaction(user_id=7)
    interaction.guild, interaction.user = guild, member
    interaction.message.id = 3
    interaction.client = types.SimpleNamespace(
        db_pool=types.SimpleNamespace(fetchval=AsyncMock(return_value=1))
    )
    monkeypatch.setattr(buttonroles.i18n, "apply_interaction_locale", AsyncMock())
    await buttonroles.ButtonRoleButton(5, "r").callback(interaction)
    assert calls == ["add"] * can
    assert ("don't have permission" in interaction.sent[0][0][0]) is (not can)


@pytest.mark.parametrize("module", [rolemenus, verification])
def test_the_other_role_surfaces_ask_the_same_question(module):
    """Their own tests cover the rest; the rank alone is no longer compared there."""
    source = open(module.__file__, encoding="utf-8").read()
    assert "modchecks.bot_can_assign_role(role, guild)" in source
    assert "role >= bot_top" not in source and "role >= guild.me.top_role" not in source


@pytest.mark.parametrize("host", ["2130706433", "127.1", "0177.0.0.1", "0x7f.1", "1.2.3.4.5", "a.0x7f."])
async def test_an_odd_address_is_never_looked_up(monkeypatch, host):
    monkeypatch.setattr(urlguard, "_resolver", None)
    monkeypatch.setattr(urlguard.aiodns, "DNSResolver", None)  # calling it would raise TypeError
    with pytest.raises(ValueError):
        await urlguard.resolve_addresses(host)
    assert await urlguard.check_query(f"http://{host}/") == urlguard.REASON_UNRESOLVABLE


async def test_a_plain_address_needs_no_lookup(monkeypatch):
    monkeypatch.setattr(urlguard.aiodns, "DNSResolver", None)
    assert await urlguard.resolve_addresses("8.8.8.8") == ["8.8.8.8"]
    assert await urlguard.check_query("http://[::1]/") == urlguard.REASON_BLOCKED_ADDRESS


async def test_a_slow_name_is_given_up(monkeypatch):
    class Slow:
        async def getaddrinfo(self, _host, **_kwargs):
            await urlguard.asyncio.Event().wait()

    monkeypatch.setattr(urlguard, "_resolver", Slow())
    monkeypatch.setattr(urlguard, "LOOKUP_SECONDS", 0.01)
    assert await urlguard.check_query("http://slow.example/") == urlguard.REASON_UNRESOLVABLE


async def test_every_answer_of_the_lookup_is_read(monkeypatch):
    nodes = [types.SimpleNamespace(addr=(a, 0)) for a in (b"1.1.1.1", b"10.0.0.1")]

    class Two:
        async def getaddrinfo(self, _host, **_kwargs):
            return types.SimpleNamespace(nodes=nodes)

    monkeypatch.setattr(urlguard, "_resolver", Two())
    assert await urlguard.check_query("http://two.example/") == urlguard.REASON_BLOCKED_ADDRESS


async def test_a_failed_search_does_not_log_the_words(caplog):
    def no_node():
        raise RuntimeError("GET /v4/loadsearch?query=my+secret+words")

    cog = types.SimpleNamespace(
        bot=types.SimpleNamespace(sl_client=types.SimpleNamespace(get_best_node=no_node)),
        _search=AsyncMock(return_value=None),
    )
    with caplog.at_level(logging.DEBUG):
        await search.run_lavasearch(cog, "my secret words")
    assert "RuntimeError" in caplog.text and "secret" not in caplog.text
