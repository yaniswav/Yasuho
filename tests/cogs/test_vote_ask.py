"""A vote is suggested at most once a day, and never to who said no or just voted."""

import asyncio
import types
from unittest.mock import AsyncMock, Mock

import discord
import pytest
from discord.ext import commands

import core

from cogs.community import vote_ask, vote_card, votes
from tools import settings
from tools.context import Context

NOW = 2_000_000_000
MEMBER, SOMEBODY = 123456789012345678, 223456789012345678


class _Pool:
    """Settings by scope and id, and whether the member voted today."""

    def __init__(self):
        self.stored, self.voted = {}, None

    async def fetchval(self, query, key):
        if "topgg_votes" in query:
            return self.voted
        return self.stored.get(("user" in query.split("FROM")[1], key))

    async def execute(self, query, key, name, value):
        import json

        blob = self.stored.setdefault(("user_settings" in query, key), {})
        blob[name] = json.loads(value)


@pytest.fixture
def world():
    settings.invalidate_all()
    pool = _Pool()
    bot = types.SimpleNamespace(db_pool=pool, user=types.SimpleNamespace(id=77))
    rolls = []
    now = [NOW]
    asker = vote_ask.Asker(bot, roll=lambda: rolls.pop(0), clock=lambda: now[0])

    async def run(*dice, command="cogs.fun.fun", name="dog", checks=(), slash=False):
        rolls[:] = dice
        ctx = types.SimpleNamespace(
            author=types.SimpleNamespace(id=MEMBER), guild=types.SimpleNamespace(id=9),
            interaction=slash and types.SimpleNamespace(
                is_expired=lambda: slash == "expired",
                response=types.SimpleNamespace(
                    type=discord.InteractionResponseType.modal if slash == "form" else None
                ),
            ) or None,
            send=AsyncMock(), last_line=None, last_line_claim=None, ask_after=False,
            command=types.SimpleNamespace(
                module=command, name=name, root_parent=None, parents=[], checks=checks
            ),
        )
        await asker.before(ctx)
        await asker.after(ctx)
        await asyncio.gather(*asker._saves)
        return ctx

    yield types.SimpleNamespace(run=run, pool=pool, now=now, asker=asker)
    settings.invalidate_all()


ASK, NO = 0.0, 0.9  # what the first roll decides
AS_MESSAGE, AS_LINE = 0.0, 0.9  # the second


async def _warm_up(world):
    for _command in range(vote_ask.COMMANDS_BEFORE):
        ctx = await world.run(ASK, AS_MESSAGE)
        assert not ctx.send.await_count


async def test_the_first_commands_ask_nothing_then_once_a_day(world):
    await _warm_up(world)
    assert not (await world.run(NO)).send.await_count
    shown = (await world.run(ASK, AS_MESSAGE)).send.await_args.kwargs
    assert shown["delete_after"] == vote_ask.SHOWN_SECONDS and "ephemeral" not in shown
    link, stop = shown["view"].children
    assert link.url == "https://top.gg/bot/77/vote"
    assert stop.item.custom_id == f"vote:stop:{MEMBER}"

    world.now[0] += vote_ask.DAY - 1
    assert not (await world.run(ASK, AS_MESSAGE)).send.await_count
    # A restart forgets the memory of the process, not the date.
    world.asker._asked.clear()
    settings.invalidate_all()
    assert not (await world.run(ASK, AS_MESSAGE)).send.await_count
    world.now[0] += 1
    assert (await world.run(ASK, AS_MESSAGE, slash=True)).send.await_args.kwargs["ephemeral"]


@pytest.mark.parametrize("change", ["voted", "member", "server"])
async def test_who_is_never_asked(world, change):
    await _warm_up(world)
    if change == "voted":
        world.pool.voted = True
    elif change == "member":
        await settings.set_user(world.pool, MEMBER, vote_ask.PREF_KEY, False)
    else:
        await settings.set_guild(world.pool, 9, vote_ask.PREF_KEY, False)
    ctx = await world.run(ASK, AS_MESSAGE)
    assert not ctx.send.await_count and ctx.last_line is None


@pytest.mark.parametrize("module, name", [
    ("cogs.moderation.moderation", "ban"), ("cogs.config.welcome", "welcome"),
    ("cogs.system.help", "help"), ("cogs.community.votes", "vote"),
    ("cogs.community.usersettings", "mydata"), ("cogs.fun.fun", "say"),
])
async def test_not_after_a_command_that_manages_something(world, module, name):
    await _warm_up(world)
    assert not (await world.run(ASK, AS_MESSAGE, command=module, name=name)).send.await_count


async def test_not_after_a_command_for_staff(world):
    @commands.has_permissions(manage_guild=True)
    async def staff(ctx):
        pass

    await _warm_up(world)
    ctx = await world.run(ASK, AS_MESSAGE, checks=staff.__commands_checks__)
    assert not ctx.send.await_count


async def test_a_line_that_was_not_shown_leaves_the_day_open(world):
    await _warm_up(world)
    ctx = await world.run(ASK, AS_LINE)
    assert "/preferences" in ctx.last_line and not ctx.send.await_count
    # The answer had no embed: the next command may ask.
    ctx = await world.run(ASK, AS_LINE)
    other = await world.run(ASK, AS_LINE)  # a second command, before the first answers
    assert ctx.last_line_claim() and not other.last_line_claim()
    assert (await world.run(ASK, AS_LINE)).last_line is None


@pytest.mark.parametrize("state", ["expired", "form"])
async def test_not_over_a_form_nor_once_discord_stopped_waiting(world, state):
    await _warm_up(world)
    assert not (await world.run(ASK, AS_MESSAGE, slash=state)).send.await_count


async def test_a_slow_database_does_not_hold_the_command(world, monkeypatch):
    await _warm_up(world)
    monkeypatch.setattr(vote_ask, "CHECK_SECONDS", 0.01)
    world.pool.fetchval = lambda *_args: asyncio.Event().wait()
    assert not (await world.run(ASK, AS_MESSAGE)).send.await_count


async def test_nothing_breaks_when_the_database_does(world, caplog):
    await _warm_up(world)
    world.pool.fetchval = AsyncMock(side_effect=OSError)
    await world.run(ASK, AS_MESSAGE)
    assert "could not be prepared" in caplog.text


@pytest.mark.parametrize("theirs", [True, False])
async def test_the_button_is_for_who_presses_it(world, make_interaction, theirs):
    interaction = make_interaction()
    interaction.client = types.SimpleNamespace(db_pool=world.pool)
    interaction.user.id = MEMBER
    button = vote_ask.StopAsking(MEMBER if theirs else SOMEBODY)
    await button.callback(interaction)
    assert not await settings.get_user(
        world.pool, interaction.user.id, vote_ask.PREF_KEY, True
    )
    # Somebody else's message stays as it is.
    assert (len(interaction.edits), len(interaction.sent)) == ((1, 0) if theirs else (0, 1))


# -- the line under an embed ------------------------------------------------------------
@pytest.fixture
def ctx(monkeypatch):
    sent = AsyncMock()
    monkeypatch.setattr(commands.Context, "send", sent)
    ctx = object.__new__(Context)
    ctx.command_failed, ctx.sent = False, sent
    ctx.interaction, ctx.message = None, types.SimpleNamespace(guild=None)
    ctx.last_line, ctx.last_line_claim = "Vote", Mock(return_value=True)
    return ctx


async def test_the_line_goes_under_the_first_embed_only(ctx):
    embed = discord.Embed(title="A").set_footer(text="By me", icon_url="https://a.example/i.png")
    await ctx.send("no embed")
    await ctx.send(embed=embed)
    await ctx.send(embed=embed)
    first, second, third = (call.kwargs.get("embed") for call in ctx.sent.await_args_list)
    assert first is None and second.footer.text == "By me\nVote"
    assert second.footer.icon_url == "https://a.example/i.png"
    assert third.footer.text == "By me" == embed.footer.text  # theirs is not changed
    ctx.last_line_claim.assert_called_once()


async def test_no_line_under_an_error_or_a_full_embed(ctx):
    ctx.command_failed = True
    await ctx.send(embed=discord.Embed(title="Refused"))
    ctx.command_failed = False
    await ctx.send(embed=discord.Embed(title="A").set_footer(text="x" * 2045))
    assert all(
        "Vote" not in (call.kwargs["embed"].footer.text or "")
        for call in ctx.sent.await_args_list
    )
    ctx.last_line_claim.assert_not_called()


async def test_nothing_is_suggested_after_a_private_answer(ctx):
    ctx.ask_after = True
    await ctx.send("Nothing is playing right now.", ephemeral=True)
    await ctx.send(embed=discord.Embed(title="A"))
    assert ctx.last_line is None and not ctx.ask_after


async def test_no_line_once_somebody_else_took_the_day(ctx):
    ctx.last_line_claim.return_value = False
    await ctx.send(embed=discord.Embed(title="A"))
    assert ctx.sent.await_args.kwargs["embed"].footer.text is None


async def test_the_bot_is_wired_for_it(monkeypatch):
    bot = core.Yasuho(db_pool=None)
    try:
        cog = votes.Votes(bot)
        await cog.cog_load()
        assert bot._before_invoke == cog.asker.before
        templates = {kind.__name__ for kind in bot._connection._view_store._dynamic_items.values()}
        assert {"StopAsking", "SeeVotes", "RemindMe"} <= templates
        await cog.cog_unload()
        assert bot._before_invoke is None
        asked = AsyncMock(return_value=types.SimpleNamespace(command=None))
        monkeypatch.setattr(commands.Bot, "get_context", asked)
        await bot.get_context(object())
        assert asked.await_args.kwargs["cls"] is Context
    finally:
        await bot.close()


@pytest.mark.parametrize("streak, words", [
    (1, "votes"), (7, "votes"), (8, "votes"), (123_456, "words " * 40)
])
def test_the_picture_is_drawn_for_any_streak(streak, words):
    assert vote_card.render("Thanks! " * 12, words, streak, words).startswith(b"\x89PNG")


def test_the_same_link_everywhere():
    assert votes.vote_url is vote_ask.vote_url
